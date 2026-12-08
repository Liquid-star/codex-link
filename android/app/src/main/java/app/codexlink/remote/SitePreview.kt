package app.codexlink.remote

import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.app.Dialog
import android.content.Intent
import android.net.Uri
import android.text.TextUtils
import android.view.View
import android.view.WindowManager
import android.webkit.CookieManager
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView
import org.json.JSONObject
import java.io.ByteArrayInputStream
import java.io.Closeable
import java.io.DataInputStream
import java.net.HttpURLConnection
import java.net.Proxy
import java.net.URL
import java.util.concurrent.atomic.AtomicBoolean

internal const val SITE_PREVIEW_START = "/api/site-preview/start"
private const val PREVIEW_BOOT = "/.__codexlink_preview__/open"
private val siteTicket = Regex("[A-Za-z0-9_-]{43}")
private val browserShell = Regex("/\\.__codexlink_preview__/browser/[a-f0-9]{32}")

internal data class SiteCarrier(val route:WorkspaceRoute,val peer:ForwardPeer,val host:String,val transport:String,val profile:String)

internal class SitePreviewTarget(val carrier:SiteCarrier, val forward:LoopbackForward):Closeable {
    val route get()=carrier.route
    override fun close(){forward.close();route.close()}
}

internal class SitePreview private constructor(
    private val target:SitePreviewTarget, private val hostId:String?, val address:String, val ticket:String, private val csrf:String
) {
    val port=target.forward.port
    val origin="http://localhost:$port"
    private val closed=AtomicBoolean(false)
    fun owns(uri:Uri):Boolean = uri.scheme=="http" && uri.encodedAuthority=="localhost:$port"

    fun handoff(uri:Uri):BrowserPreview {
        check(!closed.get()&&owns(uri)&&uri.encodedPath!=PREVIEW_BOOT){"网页暂未打开"}
        val path=buildString {
            append(uri.encodedPath?.ifEmpty{"/"}?:"/")
            uri.encodedQuery?.let{append('?');append(it)}
            uri.encodedFragment?.let{append('#');append(it)}
        }
        val browser=Connection.sitePreviewTarget(hostId)?:throw IllegalStateException("电脑连接已变化")
        val shell=try{browser.forward.previewForward()}catch(error:Exception){browser.close();throw error}
        try{
            val request=JSONObject().put("ticket",ticket).put("path",path)
                .put("port",browser.forward.port).put("shellPort",shell.port)
            val result=gateway(browser.route,"/api/site-preview/browser",csrf,request)
            val secret=result.getString("ticket")
            val landing=result.getString("path")
            val recovery=if(result.has("recovery"))result.getString("recovery") else null
            require(siteTicket.matches(secret)&&browserShell.matches(landing))
            require(recovery==null||siteTicket.matches(recovery))
            val url=Uri.parse("http://localhost:"+shell.port+landing+"#"+secret)
            return BrowserPreview(browser,shell,csrf,secret,recovery,url)
        }catch(error:Exception){
            shell.close()
            browser.close()
            throw error
        }
    }

    fun retire(){
        if(!closed.compareAndSet(false,true))return
        Thread({
            runCatching{gateway(target.route,"/api/site-preview/close",csrf,JSONObject().put("ticket",ticket))}
            target.route.close()
        },"codex-link-site-close").start()
        val storage=CookieManager.getInstance()
        storage.setCookie("$origin/","codex_link_preview_$port=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"){
            target.forward.close()
        }
    }

    companion object {
        fun prepare(hostId:String?, address:String):SitePreview {
            val target=Connection.sitePreviewTarget(hostId)
                ?:throw IllegalStateException("当前电脑未连接，或此连接只开放会话阅读")
            try{
                val session=gateway(target.route,"/api/session")
                val csrf=session.getString("csrf")
                require(siteTicket.matches(csrf))
                val request=JSONObject().put("url",address).put("port",target.forward.port)
                val result=gateway(target.route,"/api/site-preview/open",csrf,request)
                val ticket=result.getString("ticket")
                require(siteTicket.matches(ticket)&&result.getString("path")==PREVIEW_BOOT)
                return SitePreview(target,hostId,address,ticket,csrf)
            }catch(error:Exception){
                target.close()
                throw error
            }
        }
    }
}

internal class BrowserPreview(
    target:SitePreviewTarget, private val shell:LoopbackForward, csrf:String,
    private val ticket:String, private val recovery:String?, val url:Uri
) {
    val hostId=target.carrier.profile
    private val host=target.carrier.host
    private val content=target.forward
    private val gate=Any()
    private var carrier=target.carrier
    private var csrf=csrf
    private var closed=false
    private var ended=false
    private var attaching=false

    init { shell.waitPage(browserNotice(false)) }

    fun sync(source:HostConnection?){
        val online=source?.state?.takeIf{it.stage=="connected"&&it.verifiedHost==host}
        synchronized(gate){
            if(closed||ended||online?.transport==carrier.transport)return
            content.rebind(null)
            shell.rebind(null)
            if(recovery==null){
                ended=true
                shell.waitPage(browserNotice(true),ended=true)
                return
            }
            if(online==null||attaching)return
            attaching=true
        }
        Thread({
            var candidate:SiteCarrier?=null
            var installed=false
            try{
                val next=source!!.siteCarrier()?:return@Thread
                candidate=next
                if(next.host!=host||next.profile!=hostId)return@Thread
                val token=gateway(next.route,"/api/session").getString("csrf")
                require(siteTicket.matches(token))
                val request=JSONObject().put("ticket",ticket).put("recovery",recovery)
                gateway(next.route,"/api/site-preview/reattach",token,request)
                synchronized(gate){
                    if(!closed&&source.state.transport==next.transport){
                        carrier.route.close()
                        carrier=next
                        csrf=token
                        content.rebind(next.peer)
                        shell.rebind(next.peer)
                        installed=true
                    }else if(closed)runCatching{revoke(next.route,token)}
                }
            }catch(error:PreviewApiException){
                if(error.code=="preview_session"||error.status==404)synchronized(gate){
                    ended=true
                    shell.waitPage(browserNotice(true),ended=true)
                }
            }catch(_:Exception){
                // The authenticated connector may still be establishing its next route.
            }finally{
                if(!installed)candidate?.route?.close()
                val retry=synchronized(gate){attaching=false;!installed&&!ended&&!closed}
                if(retry)Connection.retryExternalPreview(this)
            }
        },"codex-link-browser-reattach").start()
    }

    fun retire(){
        val retired=synchronized(gate){
            if(closed)return
            closed=true
            shell.waitPage(browserNotice(true),ended=true)
            content.rebind(null)
            shell.rebind(null)
            carrier.route to csrf
        }
        Thread({
            try{
                runCatching{revoke(retired.first,retired.second)}
            }finally{
                shell.close()
                content.close()
                retired.first.close()
            }
        },"codex-link-browser-close").start()
    }

    private fun revoke(route:WorkspaceRoute,csrf:String){
        gateway(route,"/api/site-preview/close",csrf,JSONObject().put("ticket",ticket))
    }
}

private fun browserNotice(ended:Boolean):ByteArray{
    val refresh=if(ended)"" else "<meta http-equiv=\"refresh\" content=\"3\">"
    val message=if(ended)"网页预览已结束，请在 Codex Link 重新打开。" else "主机暂时离线，重连后网页会自动恢复。"
    return ("<!doctype html><meta charset=utf-8><meta name=viewport content=\"width=device-width, initial-scale=1\">"+
        refresh+"<title>Codex Link 网页预览</title><p>"+message+"</p>").toByteArray(Charsets.UTF_8)
}

private class PreviewApiException(val status:Int,val code:String,message:String):IllegalStateException(message)

private fun gateway(route:WorkspaceRoute,path:String,csrf:String?=null,payload:JSONObject?=null):JSONObject{
    val origin="http://127.0.0.1:"+route.port
    val connection=URL(origin+path).openConnection(Proxy.NO_PROXY) as HttpURLConnection
    try{
        connection.connectTimeout=5000;connection.readTimeout=7000;connection.instanceFollowRedirects=false
        connection.setRequestProperty("Cookie","$SESSION_COOKIE="+route.cookie)
        connection.setRequestProperty("Connection","close")
        if(payload!=null){
            val body=payload.toString().toByteArray(Charsets.UTF_8)
            connection.requestMethod="POST";connection.doOutput=true
            connection.setRequestProperty("Origin",origin)
            connection.setRequestProperty("X-CSRF-Token",csrf)
            connection.setRequestProperty("Content-Type","application/json")
            connection.setFixedLengthStreamingMode(body.size)
            connection.outputStream.use{it.write(body)}
        }
        val status=connection.responseCode
        if(status!=200){
            val length=connection.contentLength
            val code=if(length in 1..8192)runCatching{
                val data=ByteArray(length)
                DataInputStream(connection.errorStream).use{it.readFully(data)}
                JSONObject(String(data,Charsets.UTF_8)).optString("error")
            }.getOrDefault("") else ""
            val message=when(status){
                404->"这台电脑的 Codex Link 网关需要更新"
                400->"网页地址或端口无效"
                else->"电脑端暂时无法打开网页"
            }
            throw PreviewApiException(status,code,message)
        }
        val size=connection.contentLength
        check(size in 1..8192){"电脑端返回了无效的网页凭证"}
        val data=ByteArray(size)
        DataInputStream(connection.inputStream).use{it.readFully(data)}
        return JSONObject(String(data,Charsets.UTF_8))
    }finally{connection.disconnect()}
}

@SuppressLint("SetJavaScriptEnabled")
internal fun showSitePreview(activity:Activity,preview:SitePreview,onClose:()->Unit):Dialog {
    val dialog=Dialog(activity)
    val browser=WebView(activity)
    val root=LinearLayout(activity).apply{orientation=LinearLayout.VERTICAL}
    val toolbar=LinearLayout(activity).apply{orientation=LinearLayout.HORIZONTAL}
    val label=TextView(activity).apply {
        text=preview.address
        maxLines=1
        ellipsize=TextUtils.TruncateAt.MIDDLE
        gravity=android.view.Gravity.CENTER_VERTICAL
    }
    val history=Button(activity).apply{
        text="‹";contentDescription="网页上一页";isEnabled=false;setOnClickListener{browser.goBack()}
    }
    val external=Button(activity).apply{
        text="浏览器";contentDescription="在浏览器中打开";tooltipText=contentDescription
        isEnabled=false
    }
    toolbar.addView(Button(activity).apply{text="返回会话";setOnClickListener{dialog.dismiss()}})
    toolbar.addView(history)
    toolbar.addView(label,LinearLayout.LayoutParams(0,-1,1f))
    toolbar.addView(Button(activity).apply{text="⟳";contentDescription="刷新网页";setOnClickListener{browser.reload()}})
    toolbar.addView(external)
    root.addView(toolbar,LinearLayout.LayoutParams(-1,-2))
    root.addView(browser,LinearLayout.LayoutParams(-1,0,1f))
    browser.settings.apply {
        javaScriptEnabled=true;domStorageEnabled=true
        allowContentAccess=false;allowFileAccess=false
        mixedContentMode=WebSettings.MIXED_CONTENT_NEVER_ALLOW
        javaScriptCanOpenWindowsAutomatically=false;setSupportMultipleWindows(false)
        safeBrowsingEnabled=true;mediaPlaybackRequiresUserGesture=true
    }
    CookieManager.getInstance().setAcceptThirdPartyCookies(browser,false)
    browser.webViewClient=object:WebViewClient(){
        override fun shouldOverrideUrlLoading(view:WebView,request:WebResourceRequest)=!preview.owns(request.url)
        override fun shouldInterceptRequest(view:WebView,request:WebResourceRequest):WebResourceResponse? {
            if(preview.owns(request.url)||request.url.scheme in setOf("data","blob"))return null
            return WebResourceResponse("text/plain","UTF-8",403,"Blocked",emptyMap(),ByteArrayInputStream(ByteArray(0)))
        }
        override fun doUpdateVisitedHistory(view:WebView,url:String,isReload:Boolean){
            history.isEnabled=view.canGoBack()&&view.copyBackForwardList().let{
                it.currentIndex>0&&Uri.parse(it.getItemAtIndex(it.currentIndex-1).url).path!=PREVIEW_BOOT
            }
            val page=Uri.parse(url)
            external.isEnabled=preview.owns(page)&&page.encodedPath!=PREVIEW_BOOT
        }
    }
    external.setOnClickListener{
        val page=browser.url?.let(Uri::parse)?:return@setOnClickListener
        val expected=Connection.state
        external.isEnabled=false
        Thread({
            val result=runCatching{preview.handoff(page)}
            activity.runOnUiThread{
                if(!dialog.isShowing||activity.isFinishing||activity.isDestroyed){
                    result.getOrNull()?.retire()
                    return@runOnUiThread
                }
                external.isEnabled=true
                result.fold(onSuccess={handoff->
                    if(Connection.keepExternalPreview(expected,handoff)){
                        val opened=runCatching {
                            activity.startActivity(Intent(Intent.ACTION_VIEW,handoff.url).addCategory(Intent.CATEGORY_BROWSABLE))
                        }
                        if(opened.isFailure){
                            Connection.closeExternalPreview(handoff)
                            AlertDialog.Builder(activity).setMessage("这台设备暂时无法启动浏览器。")
                                .setPositiveButton("知道了",null).show()
                        }
                    }else handoff.retire()
                },onFailure={
                    AlertDialog.Builder(activity).setMessage(it.message?:"暂时无法在浏览器中打开此页。")
                        .setPositiveButton("知道了",null).show()
                })
            }
        },"codex-link-browser-open").start()
    }
    dialog.setContentView(root)
    dialog.setOnDismissListener{
        browser.stopLoading()
        browser.visibility=View.GONE
        root.removeView(browser)
        browser.destroy()
        preview.retire()
        onClose()
    }
    dialog.show()
    dialog.window?.setLayout(WindowManager.LayoutParams.MATCH_PARENT,WindowManager.LayoutParams.MATCH_PARENT)
    browser.postUrl(preview.origin+PREVIEW_BOOT,("ticket="+preview.ticket).toByteArray(Charsets.US_ASCII))
    return dialog
}
