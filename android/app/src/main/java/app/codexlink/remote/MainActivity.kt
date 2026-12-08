package app.codexlink.remote

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.app.Dialog
import android.content.Intent
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.text.InputType
import android.view.View
import android.view.WindowManager
import android.webkit.*
import android.widget.*
import android.window.OnBackInvokedCallback
import android.window.OnBackInvokedDispatcher
import org.json.JSONObject
import org.json.JSONTokener
import java.net.URLEncoder
import java.util.UUID
import javax.crypto.BadPaddingException

class MainActivity:Activity(){
    private data class HostStatusViews(val detail: TextView, val reconnect: Button)
    private companion object {
        const val CREATE_CONFIG_BACKUP = 42
        const val OPEN_CONFIG_BACKUP = 43
    }

    private lateinit var frame:FrameLayout
    private lateinit var bar:ConnectionBar
    private lateinit var connectionInfo:TextView
    private lateinit var connectionNotice:LinearLayout
    private lateinit var directReconnect:Button
    private lateinit var downloadNotice: LinearLayout
    private lateinit var downloadInfo: TextView
    private lateinit var continueDownload: Button
    private lateinit var discardDownload: Button
    private lateinit var web:WebView
    private lateinit var store:ProfileStore
    private var profiles=listOf(Profile())
    private var profilesReadable=true
    private val hostStatuses=mutableMapOf<String,HostStatusViews>()
    private var workspaceButton:Button?=null
    private val retryHandler=Handler(Looper.getMainLooper())
    private var observingConnection=false
    private val retryTick=Runnable { refreshConnectionText(Connection.state) }
    private var editingHost=false
    private var sessionUrl:String?=null
    private var sessionGeneration=-1
    private var opening=false
    private var pageEpoch=0
    private var unregisterBack:(()->Unit)?=null
    private var drafts:String?=null
    private var trustDialog:AlertDialog?=null
    private var trustQuestion:TrustQuestion?=null
    private var fileResult:ValueCallback<Array<Uri>>?=null
    private var showingSettings=false
    private var download: DownloadPlan? = null
    private var keyInput:EditText?=null
    private var configurationInProgress = false
    private var pendingProfileBackup: ByteArray? = null
    private var siteDialog:Dialog?=null
    private var siteOpening=false
    private val watch:(ConnectionState)->Unit={render(it)}
    private val watchDownload:(DownloadState)->Unit={value->
        if(!isDestroyed&&!isFinishing){
            downloadNotice.visibility=if(value.stage in setOf("running","paused","blocked"))View.VISIBLE else View.GONE
            downloadInfo.text=value.message
            continueDownload.visibility=if(value.stage=="paused")View.VISIBLE else View.GONE
            discardDownload.visibility=if(value.stage in setOf("paused","blocked"))View.VISIBLE else View.GONE
            if(value.stage=="done"||value.stage=="error"){
                FileDownloads.acknowledge(value.id)
                if(value.stage=="done"&&value.mime=="application/pdf"&&value.uri!=null)AlertDialog.Builder(this).setTitle("PDF已完整保存").setMessage("现在可以离线阅读这份PDF。")
                    .setPositiveButton("打开PDF"){_,_->runCatching{startActivity(Intent(Intent.ACTION_VIEW).setDataAndType(value.uri,"application/pdf").addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION))}.onFailure{showError("手机暂未找到PDF阅读器，文件已经保存，可从文件管理器打开。")}}
                    .setNegativeButton("稍后",null).show()
                else if(value.stage=="done")Toast.makeText(this,value.message,Toast.LENGTH_SHORT).show()else showError(value.message)
            }}
    }
    private fun dp(value:Int)=(value*resources.displayMetrics.density).toInt()
    private fun label(value:String,size:Float=14f)=TextView(this).apply{text=value;textSize=size;setTextColor(Color.rgb(37,50,43))}
    private fun button(value:String,click:()->Unit)=Button(this).apply{text=value;isAllCaps=false;setOnClickListener{click()}}
    override fun onCreate(savedInstanceState:Bundle?){
        super.onCreate(savedInstanceState)
        download = savedInstanceState?.getString("pending-download-plan")?.let {
            runCatching { DownloadPlan.fromJson(JSONObject(it)) }.getOrNull()
        }
        window.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE)
        window.statusBarColor=Color.rgb(248,250,247);window.navigationBarColor=Color.rgb(248,250,247)
        window.decorView.systemUiVisibility=View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR
        store=ProfileStore(this)
        val root=LinearLayout(this).apply{orientation=LinearLayout.VERTICAL;setBackgroundColor(Color.rgb(248,250,247))}
        root.setOnApplyWindowInsetsListener{view,insets->view.setPadding(insets.systemWindowInsetLeft,insets.systemWindowInsetTop,insets.systemWindowInsetRight,insets.systemWindowInsetBottom);insets}
        bar=ConnectionBar(this,::showSettings)
        connectionInfo=label("").apply{setPadding(dp(16),dp(10),dp(8),dp(10));setTextColor(Color.rgb(145,51,45));setTextIsSelectable(true)}
        directReconnect=button("立即重连"){
            profiles.singleOrNull{it.enabled}?.let{retryHost(it.id)}
        }
        connectionNotice=LinearLayout(this).apply{
            gravity=android.view.Gravity.CENTER_VERTICAL
            setPadding(0,0,dp(8),0)
            visibility=View.GONE
            addView(connectionInfo,LinearLayout.LayoutParams(0,-2,1f))
            addView(directReconnect,LinearLayout.LayoutParams(-2,dp(48)))
        }
        downloadInfo=label("",12f).apply{setPadding(dp(16),dp(8),dp(8),dp(8))}
        continueDownload=button("继续"){FileDownloads.resume(this)}
        discardDownload=button("放弃"){
            AlertDialog.Builder(this).setTitle("放弃这项大文件下载？")
                .setMessage("将尝试删除已写入的 .part 文件。")
                .setPositiveButton("放弃"){_,_->FileDownloads.discard(this)}
                .setNegativeButton("返回",null).show()
        }
        downloadNotice=LinearLayout(this).apply {
            gravity=android.view.Gravity.CENTER_VERTICAL
            visibility=View.GONE
            addView(downloadInfo,LinearLayout.LayoutParams(0,-2,1f))
            addView(continueDownload,LinearLayout.LayoutParams(-2,dp(48)))
            addView(discardDownload,LinearLayout.LayoutParams(-2,dp(48)))
        }
        frame=FrameLayout(this);root.addView(bar);root.addView(connectionNotice);root.addView(downloadNotice);root.addView(frame,LinearLayout.LayoutParams(-1,0,1f));setContentView(root)
        FileDownloads.restore(applicationContext)
        setupWeb()
        if(Build.VERSION.SDK_INT>=33){
            val back=OnBackInvokedCallback { handleBack() }
            onBackInvokedDispatcher.registerOnBackInvokedCallback(OnBackInvokedDispatcher.PRIORITY_DEFAULT,back)
            unregisterBack={onBackInvokedDispatcher.unregisterOnBackInvokedCallback(back)}
        }
        Connection.retireWeb={done->
            pageEpoch++;opening=false
            siteDialog?.dismiss()
            val completed=java.util.concurrent.atomic.AtomicBoolean(false)
            val finish={if(completed.compareAndSet(false,true)){
                sessionUrl=null;sessionGeneration=-1
                if(!isDestroyed){web.stopLoading();web.loadUrl("about:blank")};done()
            };Unit}
            android.os.Handler(mainLooper).postDelayed({finish()},1500)
            captureDrafts{finish()}
        }
        try {
            val running=Connection.profiles.orEmpty().associateBy{it.id}
            profiles=store.loadAll().map{saved->saved.withTransientAuth(running[saved.id])}
        }catch(error:Exception){
            profilesReadable=false
            showError(error.message?:"无法解密配置")
        }
        if(Connection.state.stage!="connected")showSettings()
    }
    override fun onStart(){
        super.onStart();observingConnection=true;Connection.observe(watch);FileDownloads.observe(watchDownload)
    }
    override fun onNewIntent(intent:Intent){
        super.onNewIntent(intent);setIntent(intent);render(Connection.state)
    }
    override fun onStop(){
        observingConnection=false
        retryHandler.removeCallbacks(retryTick)
        Connection.remove(watch)
        FileDownloads.remove(watchDownload)
        super.onStop()
    }
    override fun onSaveInstanceState(outState:Bundle){
        download?.let { outState.putString("pending-download-plan", it.toJson().toString()) }
        super.onSaveInstanceState(outState)
    }
    private fun showError(text:String){AlertDialog.Builder(this).setTitle("连接提示").setMessage(text).setPositiveButton("知道了",null).show()}
    @SuppressLint("SetJavaScriptEnabled")
    private fun setupWeb(){
        web=WebView(this)
        web.settings.apply{
            javaScriptEnabled=true;domStorageEnabled=true;allowFileAccess=false;allowContentAccess=false
            userAgentString=userAgentString+" CodexLinkNative/"+BuildConfig.VERSION_NAME+" CodexLinkSites/1"
            mixedContentMode=WebSettings.MIXED_CONTENT_NEVER_ALLOW;setSupportMultipleWindows(false)
            javaScriptCanOpenWindowsAutomatically=false;mediaPlaybackRequiresUserGesture=true
            safeBrowsingEnabled=true
        }
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG)
        CookieManager.getInstance().setAcceptCookie(true);CookieManager.getInstance().setAcceptThirdPartyCookies(web,false)
        web.webViewClient=object:WebViewClient(){
            override fun shouldOverrideUrlLoading(view:WebView,request:WebResourceRequest):Boolean{
                val url=request.url.toString()
                val trusted=NavigationPolicy.taskPage(url,sessionUrl)
                val preview=request.url.encodedPath in HTML_FRAME_PATHS
                if(!request.isForMainFrame)return !trusted||!preview
                if(trusted&&request.url.encodedPath==SITE_PREVIEW_START){
                    if(request.hasGesture()&&request.method=="GET")openSite(request.url)
                    return true
                }
                if(preview)return true
                if(NavigationPolicy.mediaPage(url,sessionUrl)){
                    if(request.hasGesture())requestDownload(url)
                    return true
                }
                if(trusted)return false
                if(request.isForMainFrame&&request.hasGesture()&&NavigationPolicy.external(url)){
                    runCatching{startActivity(Intent(Intent.ACTION_VIEW,request.url).addCategory(Intent.CATEGORY_BROWSABLE))}
                }
                return true
            }
            override fun shouldInterceptRequest(view:WebView,request:WebResourceRequest):WebResourceResponse?{
                return if(NavigationPolicy.taskPage(request.url.toString(),sessionUrl))null
                else WebResourceResponse("text/plain","UTF-8",403,"Blocked",emptyMap(),java.io.ByteArrayInputStream(ByteArray(0)))
            }
            override fun onPageFinished(view:WebView,url:String){
                if(NavigationPolicy.taskPage(url,sessionUrl)&&Uri.parse(url).path=="/"){
                    val pending=drafts
                    val workspace=Connection.state.workspace
                    val payload=if(workspace)pending else legacyDrafts(pending)
                    val code="""(() => {
                        window.codexNativeReady=true;
                        if ($workspace && sessionStorage.getItem('codex-workspace-imported')) return true;
                        if (!window.codexImportDrafts) {window.codexPendingDrafts=${payload?:"null"};return false;}
                        const imported=window.codexImportDrafts(${payload?:"null"});
                        if (imported && $workspace) sessionStorage.setItem('codex-workspace-imported','1');
                        return imported;
                    })()""".trimIndent()
                    web.evaluateJavascript(code){if(it=="true"&&drafts==pending)drafts=null}
                }
            }
            override fun onReceivedError(view:WebView,request:WebResourceRequest,error:WebResourceError){
                if(request.isForMainFrame){bar.message("页面连接暂时中断");opening=false}
            }
        }
        web.webChromeClient=object:WebChromeClient(){
            override fun onShowFileChooser(view:WebView,callback:ValueCallback<Array<Uri>>,params:FileChooserParams):Boolean{
                fileResult?.onReceiveValue(null);fileResult=callback
                val intent=Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("image/*")
                    .putExtra(Intent.EXTRA_MIME_TYPES,arrayOf("image/png","image/jpeg","image/webp")).putExtra(Intent.EXTRA_ALLOW_MULTIPLE,true)
                return try{startActivityForResult(intent,21);true}catch(_:Exception){fileResult=null;callback.onReceiveValue(null);false}
            }
        }
        web.setDownloadListener { url, _, _, _, _ -> requestDownload(url) }
    }

    private fun openSite(url:Uri){
        if(siteOpening||siteDialog!=null||Connection.state.stage!="connected")return
        val host=url.getQueryParameters("linkHost")
        val address=url.getQueryParameters("url").singleOrNull()
        if(host.size>1||address==null||address.length>4096)return
        val epoch=pageEpoch
        siteOpening=true
        Thread({
            val result=runCatching{SitePreview.prepare(host.singleOrNull(),address)}
            runOnUiThread{
                siteOpening=false
                if(isDestroyed||isFinishing||epoch!=pageEpoch){
                    result.getOrNull()?.retire()
                }else result.onSuccess{preview->
                    siteDialog=showSitePreview(this,preview){siteDialog=null}
                }.onFailure{error->
                    showError(error.message?:"当前电脑的网页暂时无法打开")
                }
            }
        },"codex-link-site-open").start()
    }

    private fun requestDownload(url:String){
        if(!NavigationPolicy.mediaPage(url,sessionUrl)||Connection.state.stage!="connected")return
        val epoch=pageEpoch
        if(download!=null||!FileDownloads.inspect(url){result->
            if(!isDestroyed&&!isFinishing&&epoch==pageEpoch){
                result.onSuccess(::chooseDownloadLocation).onFailure{error->
                    showError(if(error is DownloadIssue)error.message.orEmpty() else "无法读取原文件大小，请重试")
                }
            }
        })showError("请先完成或放弃现有的下载")
    }

    private fun chooseDownloadLocation(plan: DownloadPlan) {
        download = plan
        val intent = Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
            .setType(if (plan.file.resumable) "application/octet-stream" else plan.mime)
            .putExtra(Intent.EXTRA_TITLE, plan.suggestedName)
        if (plan.file.resumable)
            intent.addFlags(DOWNLOAD_GRANTS or Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION)
        runCatching { startActivityForResult(intent, 31) }.onFailure {
            download = null
            showError("无法打开文件保存位置")
        }
    }
    private fun captureDrafts(callback:()->Unit){
        if(sessionUrl==null){callback();return}
        web.evaluateJavascript("window.codexExportDrafts ? window.codexExportDrafts() : null"){raw->
            val value=runCatching{JSONTokener(raw).nextValue() as? JSONObject}.getOrNull()
            if(value!=null&&(!value.isNull("hostId")||(value.optJSONObject("drafts")?.length()?:0)>0)){
                val serialized=value.toString()
                if(serialized.length<=1_000_000)drafts=serialized
            }
            callback()
        }
    }
    private fun legacyDrafts(raw:String?):String? {
        val source=runCatching{JSONObject(raw?:return null)}.getOrNull()?:return null
        if(!source.optBoolean("workspace"))return raw
        val saved=source.optJSONObject("drafts")?:return null
        val prefix="codex-link:workspace/computer/"
        val keys=saved.keys().asSequence().filter{it.startsWith(prefix)}.toList()
        val primary=source.optString("hostId").removePrefix("workspace/computer/")
        val identity=if(source.optString("workspaceHost")=="computer")primary
            else keys.map{it.removePrefix(prefix).substringBefore(':')}.distinct().singleOrNull()
        if(identity==null||!identity.matches(Regex("[a-f0-9]{20,64}")))return null
        val original="$prefix$identity:"
        val legacy=JSONObject()
        for(key in keys.filter{it.startsWith(original)}){
            legacy.put("codex-link:$identity:"+key.removePrefix(original),saved.getString(key))
        }
        return JSONObject().put("hostId",identity).put("drafts",legacy)
            .put("threadId",if(source.optString("workspaceHost")=="computer")source.opt("threadId") else JSONObject.NULL)
            .toString()
    }
    private fun render(state:ConnectionState){
        if(isFinishing||isDestroyed)return
        refreshConnectionText(state)
        if(state.question!==trustQuestion){
            trustDialog?.dismiss();trustQuestion=state.question
            state.question?.let{question->
                trustDialog=AlertDialog.Builder(this).setTitle("首次连接：核对服务器指纹")
                    .setMessage("${question.host}\n\n${question.fingerprint}\n\n请与可信的服务器记录核对后再保存。")
                    .setPositiveButton("指纹一致，连接"){_,_->question.answer(true)}.setNegativeButton("取消"){_,_->question.answer(false)}
                    .setOnCancelListener{question.answer(false)}.show()
            }
        }
        if(state.stage=="connected"&&!showingSettings&&(state.url!=sessionUrl||sessionGeneration!=state.generation))openPage(state)
    }

    private fun refreshConnectionText(state:ConnectionState){
        retryHandler.removeCallbacks(retryTick)
        if(isFinishing||isDestroyed)return
        val now=SystemClock.elapsedRealtime()
        var nextTick=Long.MAX_VALUE
        fun display(value:ConnectionState):String {
            val remaining=value.retryRemaining(now)
            if(remaining!=null&&remaining>0)nextTick=minOf(nextTick,(remaining-1)%1000+1)
            return value.displayMessage(now)
        }
        val text=display(state)
        bar.message(text)
        connectionNotice.visibility=if(!showingSettings&&state.canReconnect)View.VISIBLE else View.GONE
        connectionInfo.text=text
        val direct=profiles.singleOrNull{it.enabled}
        directReconnect.visibility=if(profilesReadable&&direct?.let{hostStatus(it).canReconnect}==true)View.VISIBLE else View.GONE
        if(showingSettings&&!editingHost){
            for(host in profiles){
                val views=hostStatuses[host.id]?:continue
                val hostState=hostStatus(host)
                views.detail.text=display(hostState)
                views.reconnect.visibility=if(profilesReadable&&hostState.canReconnect)View.VISIBLE else View.GONE
            }
            workspaceButton?.visibility=if(state.stage=="connected")View.VISIBLE else View.GONE
        }
        if(observingConnection&&nextTick!=Long.MAX_VALUE)retryHandler.postDelayed(retryTick,nextTick)
    }

    private fun retryHost(id:String){
        val host=profiles.find{it.id==id}?:return
        Connection.reconnectHost(this,host)
        refreshConnectionText(Connection.state)
    }
    private fun openPage(state:ConnectionState){
        if(opening)return;opening=true;val epoch=++pageEpoch
        captureDrafts{
            Connection.bootstrap(state){result->
                if(epoch!=pageEpoch||isDestroyed)return@bootstrap
                result.onSuccess{proof->
                    // WebView cookies are scoped by host, not port. Retire every old proof first.
                    CookieManager.getInstance().removeAllCookies{
                        runOnUiThread{
                            if(epoch!=pageEpoch||showingSettings||!Connection.valid(proof)){opening=false;return@runOnUiThread}
                            CookieManager.getInstance().flush();web.clearHistory();web.clearCache(true)
                            sessionUrl=proof.url;sessionGeneration=proof.generation;opening=false;showingSettings=false
                            frame.removeAllViews();frame.addView(web,FrameLayout.LayoutParams(-1,-1))
                            val fields=linkedMapOf("ticket" to proof.ticket,"instance" to proof.instance)
                            if(proof.workspace){
                                val previous=runCatching{JSONObject(drafts?:"{}")}.getOrNull()
                                val host=previous?.optString("workspaceHost").orEmpty()
                                if(host.isNotEmpty()&&host!="null"){
                                    fields["linkHost"]=host
                                    previous?.optString("threadId")?.takeIf{it.isNotEmpty()}?.let{fields["thread"]=it}
                                }
                            }
                            val body=fields.entries.joinToString("&"){(key,value)->"$key=${URLEncoder.encode(value,"UTF-8")}"}
                            web.postUrl("${proof.url}/api/open",body.toByteArray(Charsets.UTF_8))
                        }
                    }
                }.onFailure{opening=false;showError("页面校验未完成，请重新连接电脑。")}
            }
        }
    }
    private fun showSettings(){
        editingHost=false
        keyInput=null
        hostStatuses.clear()
        workspaceButton=null
        showingSettings=true;pageEpoch++;opening=false
        val scroll=ScrollView(this)
        val list=LinearLayout(this).apply{orientation=LinearLayout.VERTICAL;setPadding(dp(22),dp(18),dp(22),dp(32))}
        scroll.addView(list);frame.removeAllViews();frame.addView(scroll)
        list.addView(label("电脑连接",26f).apply{setPadding(0,0,0,dp(14))})
        if (profilesReadable) list.addView(LinearLayout(this).apply {
            addView(button("导出配置") { exportProfiles() }, LinearLayout.LayoutParams(0, -2, 1f))
            addView(button("导入配置") { chooseProfileBackup() }, LinearLayout.LayoutParams(0, -2, 1f))
        })
        for(host in profiles){
            val row=LinearLayout(this).apply{gravity=android.view.Gravity.CENTER_VERTICAL}
            row.addView(button(host.label){editHost(host)},LinearLayout.LayoutParams(0,dp(52),1f))
            val toggle=Switch(this).apply{
                contentDescription="连接 ${host.label}"
                isChecked=host.enabled
                isEnabled=profilesReadable
                setOnCheckedChangeListener{_,checked->
                    val next=profiles.map{if(it.id==host.id)it.copy(enabled=checked)else it}
                    runCatching{saveProfiles(next);refreshConnectionText(Connection.state)}
                        .onFailure{showError(it.message?:"无法保存主机设置")}
                }
            }
            row.addView(toggle,LinearLayout.LayoutParams(dp(62),dp(52)))
            list.addView(row)
            if(profilesReadable)list.addView(button("连接方式 · ${host.route.label} ▾"){chooseRoute(host)})
            val detail=label("",12f).apply{setPadding(dp(8),dp(4),dp(8),dp(8))}
            val reconnect=button("立即重连"){retryHost(host.id)}.apply{
                contentDescription="立即重连 ${host.label}"
                visibility=View.GONE
            }
            hostStatuses[host.id]=HostStatusViews(detail,reconnect)
            list.addView(LinearLayout(this).apply{
                gravity=android.view.Gravity.CENTER_VERTICAL
                addView(detail,LinearLayout.LayoutParams(0,-2,1f))
                addView(reconnect,LinearLayout.LayoutParams(-2,dp(48)))
            })
        }
        if(profiles.size<ProfileStore.MAX_HOSTS&&profilesReadable)list.addView(button("＋ 添加主机"){
            val windowsName=if(profiles.any{it.label=="Windows"})"新电脑" else "Windows"
            val first=SshRoute(label="直连 SSH",target=Endpoint("",22,""),useJump=false)
            editHost(Profile(label=windowsName,id="host-"+UUID.randomUUID().toString().take(20),
                readOnly=true,routes=listOf(first)))
        })
        if(profilesReadable)list.addView(button("连接已启用的主机"){connectProfiles()})
        addNavigation(list)
        refreshConnectionText(Connection.state)
    }

    private fun hostStatus(host:Profile):ConnectionState {
        val running=Connection.profiles?.find{it.id==host.id}
        if(running!=null&&running.enabled!=host.enabled)
            return ConnectionState(message=if(host.enabled)"已启用，待连接" else "已停用，待应用")
        if(!host.enabled)return ConnectionState(message="已停用")
        if(running!=null&&!host.sameAppliedConnection(running)){
            val message=if(host.route!=running.route)"已选用 ${host.route.label}，待重新连接" else "连接设置已更改，待应用"
            return ConnectionState(message=message)
        }
        return Connection.hostState(host.id)?:ConnectionState(message="已启用")
    }

    private fun saveProfiles(next:List<Profile>){
        store.saveAll(next)
        profiles=next
    }

    private fun exportProfiles() {
        if (configurationInProgress) return
        promptBackupPassphrase { password ->
            configurationInProgress = true
            Thread({
                val result = try {
                    runCatching { ProfileBackup.export(store, password) }
                } finally {
                    password.fill('\u0000')
                }
                runOnUiThread {
                    if (isDestroyed || isFinishing) return@runOnUiThread
                    val encrypted = result.getOrNull()
                    if (encrypted == null) {
                        configurationInProgress = false
                        showError("无法生成加密配置，请检查已保存的设置后重试。")
                        return@runOnUiThread
                    }
                    pendingProfileBackup = encrypted
                    runCatching { startActivityForResult(ProfileBackup.createDocument(), CREATE_CONFIG_BACKUP) }
                        .onFailure {
                            pendingProfileBackup = null
                            configurationInProgress = false
                            showError("无法打开文件保存位置。")
                        }
                }
            }, "codex-link-config-export").start()
        }
    }

    private fun finishProfileExport(destination: Uri?) {
        val encrypted = pendingProfileBackup.also { pendingProfileBackup = null }
        if (destination == null || encrypted == null) {
            configurationInProgress = false
            if (destination != null) showError("导出已中断，请重新导出配置。")
            return
        }
        Thread({
            val saved = runCatching {
                require(destination.scheme == "content")
                requireNotNull(contentResolver.openOutputStream(destination, "w")).use { it.write(encrypted) }
            }.isSuccess
            runOnUiThread {
                configurationInProgress = false
                if (isDestroyed || isFinishing) return@runOnUiThread
                if (saved) Toast.makeText(this, "加密配置已保存", Toast.LENGTH_SHORT).show()
                else showError("无法保存加密配置，请另选保存位置。")
            }
        }, "codex-link-config-save").start()
    }

    private fun chooseProfileBackup() {
        if (configurationInProgress) return
        configurationInProgress = true
        runCatching { startActivityForResult(ProfileBackup.selectDocument(), OPEN_CONFIG_BACKUP) }
            .onFailure {
                configurationInProgress = false
                showError("无法打开配置文件选择器。")
            }
    }

    private fun unlockProfileBackup(source: Uri) {
        promptBackupPassphrase(creating = false) { password ->
            configurationInProgress = true
            Thread({
                val result = try {
                    runCatching {
                        require(source.scheme == "content")
                        val encrypted = requireNotNull(contentResolver.openInputStream(source)).use {
                            it.readBytesBounded(ProfileBackup.MAX_FILE_BYTES)
                        }
                        ProfileBackup.decode(encrypted, password)
                    }
                } finally {
                    password.fill('\u0000')
                }
                runOnUiThread {
                    configurationInProgress = false
                    if (isDestroyed || isFinishing) return@runOnUiThread
                    result.onSuccess(::confirmProfileImport).onFailure {
                        if (it is BadPaddingException) {
                            AlertDialog.Builder(this).setTitle("无法解锁配置")
                                .setMessage("备份口令不正确，或文件已损坏。")
                                .setNegativeButton("取消", null)
                                .setPositiveButton("重新输入") { _, _ -> unlockProfileBackup(source) }.show()
                        } else {
                            showError("无法读取配置备份，请选择 Codex Link 导出的 .cdxconfig 文件。")
                        }
                    }
                }
            }, "codex-link-config-import").start()
        }
    }

    private fun confirmProfileImport(backup: SavedProfiles) {
        val merged = mergeImportedProfiles(profiles, backup.profiles)
        if (merged.size > ProfileStore.MAX_HOSTS) {
            showError("导入后会超过 ${ProfileStore.MAX_HOSTS} 台电脑的上限，请先移除不用的主机。")
            return
        }
        val added = merged.size - profiles.size
        val replaced = backup.profiles.size - added
        val report = backup.profiles.joinToString("、") { it.label }
        AlertDialog.Builder(this).setTitle("确认导入配置")
            .setMessage("$report\n\n将新增 $added 台、更新 $replaced 台。导入后可以手动连接。")
            .setNegativeButton("取消", null)
            .setPositiveButton("导入") { _, _ ->
                runCatching { store.saveRestoredProfiles(merged, backup.hostPins) }
                    .onSuccess { saved ->
                        if (saved) {
                            profiles = merged
                            showSettings()
                            Toast.makeText(this, "配置已导入", Toast.LENGTH_SHORT).show()
                        } else {
                            showError("备份的服务器指纹与此手机已有记录冲突，配置未导入。")
                        }
                    }
                    .onFailure { showError("无法保存加密配置。") }
            }.show()
    }

    private fun saveHost(value:Profile){
        saveProfiles(if(profiles.any{it.id==value.id})profiles.map{if(it.id==value.id)value else it} else profiles+value)
    }

    private fun chooseRoute(host:Profile){
        val current=profiles.first{it.id==host.id}
        val choices=current.routes.map{it.label}.toTypedArray()
        val dialog=AlertDialog.Builder(this).setTitle("${current.label} · 连接方式")
            .setSingleChoiceItems(choices,current.routes.indexOf(current.route)){window,index->
                runCatching{saveHost(current.copy(selectedRouteId=current.routes[index].id))}
                    .onSuccess{window.dismiss();showSettings()}
                    .onFailure{showError("无法保存连接方式")}
            }
            .setPositiveButton("编辑当前方式"){_,_->editHost(current)}
            .setNegativeButton("取消",null)
        if(current.routes.size<Profile.MAX_ROUTES){
            dialog.setNeutralButton("添加连接方式"){_,_->
                val title=when{
                    current.routes.none{it.label.equals("FRP",ignoreCase=true)}->"FRP"
                    else -> "直连 SSH ${current.routes.size+1}"
                }
                val route=SshRoute(id="route-"+UUID.randomUUID().toString().take(20),label=title,
                    target=Endpoint("",0,current.route.target.user),useJump=false,preinstalled=current.route.preinstalled)
                editHost(current,route)
            }
        }
        dialog.show()
    }

    private fun connectProfiles(){
        try{
            val enabled=profiles.filter{it.enabled}
            if(enabled.isEmpty()){
                store.saveAll(profiles)
                if(Connection.state.stage!="ready")
                    startService(Intent(this,ConnectionService::class.java).setAction("disconnect"))
                showSettings()
                return
            }
            for(host in enabled){
                try{host.validateForConnection()}catch(problem:IllegalArgumentException){
                    throw IllegalArgumentException("${host.label} · ${host.route.label} · ${problem.message}")
                }
            }
            store.saveAll(profiles)
            if(Build.VERSION.SDK_INT>=33&&checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)!=android.content.pm.PackageManager.PERMISSION_GRANTED)
                requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS),22)
            captureDrafts{
                pageEpoch++;opening=false;sessionGeneration=-1;showingSettings=false;editingHost=false
                val progress=LinearLayout(this).apply{
                    orientation=LinearLayout.VERTICAL;gravity=android.view.Gravity.CENTER
                    addView(ProgressBar(this@MainActivity))
                    addView(label("正在建立私人连接…").apply{setPadding(0,dp(20),0,0)})
                }
                frame.removeAllViews();frame.addView(progress)
                ConnectionService.pending=profiles
                startForegroundService(Intent(this,ConnectionService::class.java))
            }
        }catch(problem:Exception){showError(problem.message?:"连接配置无效")}
    }

    private fun addNavigation(form:LinearLayout){
        val back=button("返回工作台"){returnToWorkspace()}
        workspaceButton=back
        back.visibility=if(Connection.state.stage=="connected")View.VISIBLE else View.GONE
        form.addView(back)
        if(Connection.state.stage!="ready")form.addView(button("断开所有连接"){
            startService(Intent(this,ConnectionService::class.java).setAction("disconnect"))
            bar.message("已断开，电脑任务继续运行")
        })
    }

    private fun returnToWorkspace(){
        val current=Connection.state
        if(current.stage!="connected")return
        showingSettings=false
        editingHost=false
        refreshConnectionText(current)
        if(sessionGeneration==current.generation&&sessionUrl==current.url){
            frame.removeAllViews()
            frame.addView(web)
        }else openPage(current)
    }

    private fun editHost(profile:Profile, route:SshRoute=profile.route){
        if(!profilesReadable)return
        val existingHost=profiles.any{it.id==profile.id}
        val existingRoute=profile.routes.any{it.id==route.id}
        editingHost=true
        showingSettings=true;pageEpoch++;opening=false
        val scroll=ScrollView(this);val form=LinearLayout(this).apply{orientation=LinearLayout.VERTICAL;setPadding(dp(22),dp(18),dp(22),dp(32))};scroll.addView(form)
        frame.removeAllViews();frame.addView(scroll)
        form.addView(label(when{
            !existingHost->"添加主机"
            !existingRoute->"添加连接方式"
            else->"编辑连接方式"
        },26f))
        fun input(title:String,value:String,secret:Boolean=false,number:Boolean=false):EditText{
            form.addView(label(title).apply{setPadding(0,dp(18),0,dp(4))})
            return EditText(this).apply{setText(value);setSingleLine();textSize=15f
                inputType=when{secret->InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
                    number->InputType.TYPE_CLASS_NUMBER;else->InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS}
                importantForAutofill=View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS
                form.addView(this,LinearLayout.LayoutParams(-1,dp(48)))}
        }
        val name=input("电脑名称",profile.label)
        val hostIdentity=input("网关主机标识",profile.gatewayIdentity.ifEmpty{Connection.hostIdentity(profile.id).orEmpty()})
        form.addView(label("同一台电脑的所有连接方式共用这个标识。",12f))
        val readOnly=CheckBox(this).apply{text="仅允许会话阅读";isChecked=profile.readOnly};form.addView(readOnly)
        val routeName=input("连接方式名称",route.label)
        val preinstalled=CheckBox(this).apply{text="连接预装网关（Windows 等）";isChecked=route.preinstalled};form.addView(preinstalled)
        val useJump=CheckBox(this).apply{text="通过 SSH 跳板连接";isChecked=route.useJump};form.addView(useJump)
        val jumpStart=form.childCount
        val jumpHost=input("跳板地址",route.jump.host);val jumpPort=input("跳板端口",route.jump.port.toString(),number=true)
        val jumpUser=input("跳板 SSH 用户名",route.jump.user);val jumpPassword=input("跳板 SSH 密码",route.jump.password,secret=true)
        val jumpFields=(jumpStart until form.childCount).map{form.getChildAt(it)}
        val targetNote=label("",12f);form.addView(targetNote)
        val targetHost=input("电脑 SSH 地址",route.target.host)
        val targetPort=input("电脑 SSH 端口",route.target.port.takeIf{it>0}?.toString().orEmpty(),number=true)
        val targetUser=input("电脑 SSH 用户名",route.target.user);val targetPassword=input("电脑 SSH 密码",route.target.password,secret=true)
        val key=input("SSH 私钥",route.privateKey,secret=true).apply{setSingleLine(false);minLines=2;maxLines=5}
        keyInput=key
        form.addView(button("从文件导入私钥"){
            runCatching{startActivityForResult(Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*"),41)}
                .onFailure{showError("无法打开私钥文件选择器")}
        })
        form.addView(label("导入解压后的 .key 文件。若使用跳板，同一把公钥需在两端分别登记。",12f))
        val passphrase=input("私钥解锁口令",route.passphrase,secret=true)
        if(!existingRoute && profile.route.privateKey.isNotBlank()){
            form.addView(button("沿用「${profile.route.label}」的 SSH 私钥"){
                key.setText(profile.route.privateKey)
                passphrase.setText(profile.route.passphrase)
            })
        }
        val remember=CheckBox(this).apply{text="在此手机安全保存此方式的认证信息";isChecked=route.remember};form.addView(remember)
        form.addView(label("保存的信息使用 Android 系统密钥加密；密码只用于 SSH 认证。",12f))
        fun enabled(){
            for(view in jumpFields)view.visibility=if(useJump.isChecked)View.VISIBLE else View.GONE
            targetNote.text=if(useJump.isChecked)"填写从跳板访问到的电脑 SSH 入口。" else "直连或 FRP 可填写已配对的 SSH 地址与端口。"
        }
        useJump.setOnCheckedChangeListener{_,_->enabled()};enabled()
        val error=label("").apply{setTextColor(Color.rgb(164,56,56))};form.addView(error)
        form.addView(button(if(existingRoute)"保存连接方式" else "保存并选用"){
            try{
                val edited=route.copy(label=routeName.text.toString().trim(),
                    jump=Endpoint(jumpHost.text.toString().trim(),jumpPort.text.toString().toIntOrNull()?:0,jumpUser.text.toString().trim(),jumpPassword.text.toString()),
                    target=Endpoint(targetHost.text.toString().trim(),targetPort.text.toString().toIntOrNull()?:0,targetUser.text.toString().trim(),targetPassword.text.toString()),
                    useJump=useJump.isChecked,privateKey=key.text.toString().trim(),passphrase=passphrase.text.toString(),
                    remember=remember.isChecked,preinstalled=preinstalled.isChecked)
                val next=profile.copy(label=name.text.toString().trim(),
                    expectedHost=hostIdentity.text.toString().trim().lowercase(),readOnly=readOnly.isChecked)
                    .saveRoute(edited,select=!existingRoute)
                saveHost(next)
                showSettings()
            }catch(problem:Exception){error.text=problem.message?:"连接配置无效"}
        },LinearLayout.LayoutParams(-1,dp(56)).apply{topMargin=dp(20)})
        form.addView(button("返回主机列表"){showSettings()})
        if(existingRoute && profile.routes.size>1)form.addView(button("移除此连接方式"){
            AlertDialog.Builder(this).setMessage("移除「${profile.label}」的「${route.label}」连接方式？")
                .setNegativeButton("取消",null).setPositiveButton("移除"){_,_->
                    runCatching{saveHost(profile.removeRoute(route.id));showSettings()}
                        .onFailure{showError("无法移除此连接方式")}
                }.show()
        })
        if(profile.id!="computer"&&existingHost&&existingRoute)form.addView(button("移除主机配置"){
            AlertDialog.Builder(this).setMessage("移除此手机上的「${profile.label}」配置？")
                .setNegativeButton("取消",null).setPositiveButton("移除"){_,_->
                    val next=profiles.filter{it.id!=profile.id}
                    runCatching{saveProfiles(next);showSettings()}
                        .onFailure{showError("无法移除这台主机的配置")}
                }.show()
        })
    }
    @Deprecated("Activity back handling")
    override fun onBackPressed()=handleBack()

    private fun handleBack(){
        siteDialog?.let{it.dismiss();return}
        if(editingHost){showSettings();return}
        if(showingSettings&&Connection.state.stage=="connected"){returnToWorkspace();return}
        if(!showingSettings&&sessionUrl!=null){
            if(web.canGoBack()){
                val history=web.copyBackForwardList()
                val previous=if(history.currentIndex>0)history.getItemAtIndex(history.currentIndex-1)?.url else null
                if(NavigationPolicy.canReturnFromMedia(web.url,previous,sessionUrl)){web.goBack();return}
            }
            val epoch=pageEpoch
            web.evaluateJavascript("window.codexGoBack ? window.codexGoBack() : false"){
                if(it!="true"&&!isDestroyed&&!isFinishing&&epoch==pageEpoch)moveTaskToBack(true)
            }
            return
        }
        moveTaskToBack(true)
    }
    @Deprecated("Activity result")
    override fun onActivityResult(requestCode:Int,resultCode:Int,data:Intent?){
        super.onActivityResult(requestCode,resultCode,data)
        if (requestCode == CREATE_CONFIG_BACKUP) {
            finishProfileExport(data?.data?.takeIf { resultCode == RESULT_OK })
            return
        }
        if (requestCode == OPEN_CONFIG_BACKUP) {
            configurationInProgress = false
            data?.data?.takeIf { resultCode == RESULT_OK }?.let(::unlockProfileBackup)
            return
        }
        if(requestCode==21){val values=if(resultCode==RESULT_OK){data?.clipData?.let{clip->(0 until minOf(clip.itemCount,4)).map{clip.getItemAt(it).uri}.toTypedArray()}
            ?:data?.data?.let{arrayOf(it)}}else null;fileResult?.onReceiveValue(values);fileResult=null}
        if(requestCode==41&&resultCode==RESULT_OK){val uri=data?.data;val destination=keyInput
            if(uri!=null&&destination!=null)Thread({
                val result=runCatching{
                    val bytes=contentResolver.openInputStream(uri)?.use{it.readBytesBounded(65536)}?:throw IllegalArgumentException("无法读取所选文件")
                    SshKeyInput.normalize(String(bytes,Charsets.UTF_8))
                }
                runOnUiThread{if(!isDestroyed&&keyInput===destination){result.onSuccess{destination.setText(it);Toast.makeText(this,"私钥已导入，请填写解锁口令",Toast.LENGTH_SHORT).show()}
                    .onFailure{showError("请选择解压后的 .key 私钥文件，不能选择 ZIP、公钥或口令文件。")}}}
            },"codex-link-key-import").start()
        }
        if (requestCode == 31) {
            val pending = download.also { download = null }
            val destination = data?.data
            if (resultCode == RESULT_OK && destination != null) {
                if (pending == null) showError("请返回会话重新打开文件")
                else if (!FileDownloads.start(this, pending, destination, data.flags))
                    showError("请先完成或放弃现有的下载")
            }
        }
    }
    private fun java.io.InputStream.readBytesBounded(limit:Int):ByteArray{
        val output=java.io.ByteArrayOutputStream();val buffer=ByteArray(4096)
        while(true){val count=read(buffer);if(count<0)break;require(output.size()+count<=limit);output.write(buffer,0,count)}
        return output.toByteArray()
    }
    override fun onDestroy(){unregisterBack?.invoke();siteDialog?.dismiss();pageEpoch++;keyInput=null;Connection.retireWeb=null;trustDialog?.dismiss();fileResult?.onReceiveValue(null);web.stopLoading();web.destroy();super.onDestroy()}
}
