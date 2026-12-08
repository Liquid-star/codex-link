package app.codexlink.remote

import android.content.Context
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.webkit.CookieManager
import java.io.ByteArrayOutputStream
import java.io.Closeable
import java.util.UUID
import java.util.concurrent.CopyOnWriteArrayList
import java.util.zip.ZipInputStream

private class WorkspaceAssets(private val app:Context){
    private val assets by lazy { readAssets() }

    private fun readAssets(only:String?=null):Map<String,ByteArray> {
        val result=linkedMapOf<String,ByteArray>()
        ZipInputStream(app.assets.open("backend.zip")).use{zip->
            val buffer=ByteArray(16384)
            var total=0
            while(true){
                val entry=zip.nextEntry?:break
                val name=entry.name.removePrefix("web/")
                if(entry.isDirectory||name==entry.name||assetType(name)==null)continue
                val selected=if(only==null)name!=FLOW_ENGINE else name==only
                if(!selected)continue
                val data=ByteArrayOutputStream()
                while(true){
                    val count=zip.read(buffer)
                    if(count<0)break
                    total+=count
                    check(total<=2*1024*1024){"包内工作台资源超出限制"}
                    data.write(buffer,0,count)
                }
                result[name]=data.toByteArray()
                if(only!=null)break
            }
        }
        return result
    }

    fun read(path:String)=if(path==FLOW_ENGINE)readAssets(path)[path] else assets[path]
}

private class ConnectedHost(val profile:Profile, val tunnel:HostConnection?) : WorkspaceEndpoint {
    override val id=profile.id
    override val label=profile.label
    override val readOnly=profile.readOnly
    override fun status():WorkspaceStatus {
        val value=tunnel?.state
        val status=when(value?.stage){
            null->"disabled"
            "connected"->"online"
            "ready","retry","error"->"offline"
            else->"connecting"
        }
        return WorkspaceStatus(status,value?.transport.orEmpty(),value?.instance)
    }
    override fun route()=tunnel?.route()
    override fun expired(route:WorkspaceRoute){tunnel?.expire(route.cookie)}
}

/** Coordinates the visible page. Background SSH workers never clear WebView cookies. */
object Connection {
    private data class Start(val context:Context,val profiles:List<Profile>)
    private class Active(
        val hosts:List<ConnectedHost>, val direct:HostConnection?, val hub:WorkspaceServer?,
        val generation:Int, val identity:String=UUID.randomUUID().toString()
    ) {
        fun close(){
            direct?.retireWeb=null
            hosts.forEach{it.tunnel?.disconnect()}
            hub?.close()
        }
    }

    private val main=Handler(Looper.getMainLooper())
    private val listeners=CopyOnWriteArrayList<(ConnectionState)->Unit>()
    @Volatile var state=ConnectionState()
        private set
    @Volatile var profiles:List<Profile>?=null
        private set
    @Volatile private var active:Active?=null
    var retireWeb:((()->Unit)->Unit)?=null
    private var requested:Start?=null
    @Volatile private var replacing=false
    private var generation=0
    private var cookieRetirement:MutableList<()->Unit>?=null
    private var externalPreview:BrowserPreview?=null

    fun observe(listener:(ConnectionState)->Unit){listeners.add(listener);listener(state)}
    fun remove(listener:(ConnectionState)->Unit){listeners.remove(listener)}
    private fun publish(value:ConnectionState){state=value;listeners.forEach{it(value)}}

    fun connect(context:Context,config:List<Profile>){
        if(config.none{it.enabled}){disconnect();return}
        requested=Start(context.applicationContext,config.toList())
        replace()
    }

    fun disconnect(){
        requested=null
        replace()
    }

    private fun retireBrowser(done:()->Unit){
        cookieRetirement?.let{it.add(done);return}
        cookieRetirement=mutableListOf(done)
        val clear={
            CookieManager.getInstance().removeAllCookies{
                main.post{
                    CookieManager.getInstance().flush()
                    val waiting=cookieRetirement.orEmpty().toList()
                    cookieRetirement=null
                    waiting.forEach{it()}
                }
            }
            Unit
        }
        val retire=retireWeb
        if(retire==null)clear() else retire(clear)
    }

    private fun replace(){
        if(replacing)return
        val previous=active
        replacing=true
        externalPreview?.let { preview ->
            if(requested?.profiles?.any{it.id==preview.hostId&&it.enabled&&!it.readOnly}==true)preview.sync(null)
            else closeExternalPreview(preview)
        }
        generation++
        publish(ConnectionState(if(requested==null)"ready" else "connecting",
            if(requested==null)"已断开，电脑上的任务继续运行" else "正在建立私人连接",generation=generation))
        val finish={
            previous?.close()
            active=null
            replacing=false
            val next=requested
            requested=null
            if(next!=null)start(next)
        }
        if(previous==null)finish() else retireBrowser(finish)
    }

    private fun start(next:Start){
        profiles=next.profiles
        val workspace=next.profiles.size>1||next.profiles.any{it.route.preinstalled||it.readOnly}
        try{
            val hosts=next.profiles.map{ConnectedHost(it, if(it.enabled)HostConnection(workspace) else null)}
            val direct=if(workspace)null else hosts.single().tunnel
            val hub=if(workspace)WorkspaceServer(hosts,WorkspaceAssets(next.context)::read) else null
            val opened=Active(hosts,direct,hub,generation)
            active=opened
            direct?.retireWeb={done->
                if(active!==opened)done() else retireBrowser(done)
            }
            for(host in hosts){
                val tunnel=host.tunnel?:continue
                tunnel.observe{if(active===opened&&!replacing)update(opened)}
            }
            for(host in hosts)host.tunnel?.connect(next.context,host.profile)
            update(opened)
        }catch(_:Exception){
            active?.close()
            active=null
            publish(ConnectionState("error","无法开启私人主机连接，请检查配置后重试",generation=generation))
        }
    }

    private fun update(workspace:Active){
        updateExternalPreview(workspace)
        val hub=workspace.hub
        if(hub==null){
            val direct=workspace.direct?.state?:ConnectionState()
            publish(direct.copy(generation=workspace.generation))
            return
        }
        val enabled=workspace.hosts.count{it.profile.enabled}
        val connected=workspace.hosts.count{it.status().status=="online"}
        val question=workspace.hosts.firstNotNullOfOrNull{it.tunnel?.state?.question}
        publish(ConnectionState("connected","已连接 $connected / $enabled 台主机 · SSH 私人通道",
            hub.origin,hub.instance,question,workspace.generation,workspace.identity,workspace=true))
    }

    private fun updateExternalPreview(workspace:Active) {
        val preview=externalPreview?:return
        val endpoint=workspace.hosts.find{it.id==preview.hostId&&it.profile.enabled&&!it.readOnly}
        if(endpoint==null)closeExternalPreview(preview)
        else preview.sync(endpoint.tunnel)
    }

    internal fun retryExternalPreview(preview:BrowserPreview) {
        main.postDelayed({
            if(externalPreview===preview&&!replacing)active?.let(::updateExternalPreview)
        },3000)
    }

    fun hostState(id:String):ConnectionState?=active?.hosts?.find{it.id==id}?.tunnel?.state

    fun reconnectHost(context:Context, profile:Profile):Boolean {
        if (replacing || !profile.enabled) return false
        val host = active?.hosts?.find { it.id == profile.id } ?: return false
        if (!profile.sameAppliedConnection(host.profile)) return false
        return host.tunnel?.connect(context, host.profile, retryOnly = true) ?: false
    }

    fun hostIdentity(id:String):String?=active?.hosts?.find{it.id==id}?.tunnel?.state?.verifiedHost

    internal fun downloadSource(url: String): DownloadSource? {
        val current = active ?: return null
        if (replacing || state.stage != "connected" || !NavigationPolicy.taskPage(url, state.url)) return null
        val uri = Uri.parse(url)
        if (uri.encodedPath != "/api/media" || uri.fragment != null || uri.getQueryParameter("preview") == "1") return null
        val host = if (current.hub != null) {
            val id = uri.getQueryParameters("linkHost").singleOrNull() ?: return null
            current.hosts.find { it.id == id } ?: return null
        } else current.hosts.single()
        val identity = host.tunnel?.state?.verifiedHost ?: return null
        val path = Uri.Builder().path("/api/media")
        for (name in listOf("thread", "path", "project", "upload")) {
            if (uri.getQueryParameters(name).size > 1) return null
            // The workspace builds URLs with URLSearchParams, which encodes spaces as '+'.
            uri.getQueryParameter(name)?.let { path.appendQueryParameter(name, it) }
        }
        path.appendQueryParameter("download", "1")
        return if (active === current && !replacing) DownloadSource(host.id, identity, path.build().toString()) else null
    }

    internal fun downloadRoute(source: DownloadSource): WorkspaceRoute? {
        if (replacing) return null
        val host = active?.hosts?.find { it.id == source.profile } ?: return null
        return host.tunnel?.route(source.host)
    }

    internal fun sitePreviewTarget(hostId:String?):SitePreviewTarget? {
        if(replacing)return null
        val current=active?:return null
        val host=if(current.hub==null&&hostId==null)current.hosts.singleOrNull()
            else current.hosts.find{it.id==hostId}
        if(host==null||host.readOnly)return null
        return host.tunnel?.sitePreviewTarget()
    }
    internal fun keepExternalPreview(expected:ConnectionState, preview:BrowserPreview):Boolean {
        if(replacing||!matches(expected))return false
        externalPreview?.let(::closeExternalPreview)
        externalPreview=preview
        return true
    }
    internal fun closeExternalPreview(preview:BrowserPreview){
        if(externalPreview===preview){
            externalPreview=null
            preview.retire()
        }
    }

    internal fun expireDownloadRoute(source: DownloadSource, cookie: String) {
        val host = active?.hosts?.find { it.id == source.profile }?.tunnel ?: return
        if (host.state.verifiedHost == source.host) host.expire(cookie)
    }

    fun bootstrap(expected:ConnectionState,callback:(Result<Bootstrap>)->Unit){
        val current=active
        if(current==null||!matches(expected)){
            callback(Result.failure(IllegalStateException("连接已变化")))
            return
        }
        val hub=current.hub
        if(hub!=null){
            callback(runCatching{
                val proof=hub.ticket()
                Bootstrap(hub.origin,proof.ticket,proof.instance,current.generation,current.identity,workspace=true)
            })
        }else{
            val direct=current.direct?:return
            direct.bootstrap(direct.state){result->
                callback(result.map{it.copy(generation=current.generation)})
            }
        }
    }

    private fun matches(expected:ConnectionState):Boolean =
        state.stage=="connected"&&state.generation==expected.generation&&state.url==expected.url&&
            state.transport==expected.transport

    fun valid(proof:Bootstrap):Boolean {
        val current=active?:return false
        if(replacing||state.stage!="connected"||state.generation!=proof.generation||state.url!=proof.url||state.transport!=proof.transport)return false
        val direct=current.direct
        return if(direct!=null)direct.valid(proof.copy(generation=direct.state.generation)) else current.hub!=null
    }

    fun pageLease(transport:String):Closeable{
        val workspace=active?:throw IllegalStateException("连接已变化")
        check(state.stage=="connected"&&state.transport==transport)
        return workspace.hub?.lease()?:workspace.direct!!.pageLease(transport)
    }

    internal fun quote(value:String)="'"+value.replace("'","'\"'\"'")+"'"
}
