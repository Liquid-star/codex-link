package app.codexlink.remote

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import com.jcraft.jsch.*
import org.bouncycastle.jce.provider.BouncyCastleProvider
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.net.HttpURLConnection
import java.net.Proxy
import java.net.URL
import java.security.MessageDigest
import java.security.Security
import java.util.Base64
import java.util.UUID
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

class TrustQuestion(val host:String,val fingerprint:String) {
    private val latch=CountDownLatch(1)
    @Volatile private var accepted=false
    fun answer(value:Boolean){accepted=value;latch.countDown()}
    fun await()=latch.await(120,TimeUnit.SECONDS)&&accepted
}
data class ConnectionState(val stage:String="ready",val message:String="连接你的电脑",val url:String?=null,
    val instance:String?=null,val question:TrustQuestion?=null,val generation:Int=0,val transport:String="",val workspace:Boolean=false,
    val verifiedHost:String?=null,val retryAtMs:Long?=null) {
    internal val canReconnect get() = stage == "retry" || stage == "error"

    internal fun retryRemaining(nowMs: Long): Long? =
        if (stage == "retry") retryAtMs?.let { (it - nowMs).coerceAtLeast(0) } else null

    internal fun displayMessage(nowMs: Long): String {
        if (stage != "retry") return message
        val remaining = retryRemaining(nowMs)
        val retry = when {
            remaining == null -> "正在准备重连"
            remaining == 0L -> "正在重连"
            else -> "${(remaining + 999) / 1000} 秒后重连"
        }
        return "$message · $retry"
    }
}

internal fun retryDelayMillis(attempt: Int): Long = minOf(30_000L, 2_000L shl minOf(attempt - 1, 4))

internal fun awaitRetryDeadline(
    deadlineMs: Long,
    active: () -> Boolean,
    clock: () -> Long = SystemClock::elapsedRealtime,
    sleep: (Long) -> Unit = Thread::sleep
) {
    while (active()) {
        val remaining = deadlineMs - clock()
        if (remaining <= 0) return
        sleep(minOf(remaining, 1000))
    }
}

data class Bootstrap(val url:String,val ticket:String,val instance:String,val generation:Int,val transport:String,val workspace:Boolean=false)
private class ConnectionFailure(message:String):Exception(message)

internal class HostConnection(private val workspace:Boolean=false) {
    private val main=Handler(Looper.getMainLooper())
    private val listeners=CopyOnWriteArrayList<(ConnectionState)->Unit>()
    private val gate=Any()
    @Volatile var state=ConnectionState();private set
    @Volatile private var generation=0
    @Volatile private var stopped=true
    @Volatile private var target:Session?=null
    @Volatile private var jump:Session?=null
    private var webForward:LoopbackForward?=null
    private var remoteCookie:String?=null
    @Volatile private var worker:Thread?=null
    private var retirement=CountDownLatch(0)
    var retireWeb:((()->Unit)->Unit)?=null
    var profile:Profile?=null;private set
    private var device=""
    fun observe(callback:(ConnectionState)->Unit){listeners.add(callback);callback(state)}
    fun remove(callback:(ConnectionState)->Unit){listeners.remove(callback)}
    private fun active(run:Int)=!stopped&&generation==run
    private fun publish(value:ConnectionState,run:Int){
        synchronized(gate){if(generation!=run)return;state=value.copy(generation=run)}
        main.post {if(generation==run)listeners.forEach{it(state)}}
    }
    fun disconnect(){
        val run:Int
        synchronized(gate){stopped=true;generation++;run=generation;state.question?.answer(false)
            worker?.interrupt()}
        retireCurrent(run)
        publish(ConnectionState(message="已断开，电脑上的任务继续运行"),run)
    }
    private fun retireCurrent(expectedRun:Int):CountDownLatch{
        val oldTarget:Session?;val oldJump:Session?;val oldForward:LoopbackForward?;val complete:CountDownLatch
        synchronized(gate){
            if(generation!=expectedRun)return CountDownLatch(0)
            if(target==null&&jump==null&&webForward==null)return retirement
            oldTarget=target;oldJump=jump;oldForward=webForward;target=null;jump=null;webForward=null
            remoteCookie=null
            complete=CountDownLatch(1);retirement=complete
        }
        val finish={
            Thread({
                try{oldForward?.close();oldTarget?.disconnect();oldJump?.disconnect()}
                finally{complete.countDown()}
            },"codex-link-retire").start()
        }
        val retire=retireWeb
        if(retire==null)finish() else main.post{retire(finish)}
        return complete
    }
    fun connect(context:Context,config:Profile,retryOnly:Boolean=false):Boolean{
        val connecting = ConnectionState("connecting", if (retryOnly) "正在重连 ${config.label}" else "正在连接 ${config.label}")
        val run = synchronized(gate) {
            if (retryOnly && (stopped || !state.canReconnect)) return false
            generation++
            state.question?.answer(false)
            worker?.interrupt()
            stopped = false
            profile = config
            state = connecting.copy(generation = generation)
            generation
        }
        val previous = retireCurrent(run)
        publish(connecting, run)
        val app=context.applicationContext
        device = try {
            val prefs = app.getSharedPreferences("codex-link-device", Context.MODE_PRIVATE)
            synchronized(HostConnection::class.java) {
                prefs.getString("id", null) ?: UUID.randomUUID().toString().also {
                    check(prefs.edit().putString("id", it).commit())
                }
            }
        } catch (_: Exception) {
            publish(ConnectionState("error", "无法读取设备标识，请稍后重试"), run)
            return false
        }
        val next = Thread({
            if (!awaitRetirement(previous, run)) return@Thread
            var attempt=0
            while(active(run)){
                if (attempt > 0) publish(ConnectionState("connecting", "正在重连 ${config.label}"), run)
                var operation="准备连接"
                try{
                    establish(app,config,run){operation=it};attempt=0
                    while(active(run)){
                        Thread.sleep(12000)
                        operation="检查 SSH 通道"
                        check(target?.isConnected==true&&(!config.route.useJump||jump?.isConnected==true)){"SSH 连接已中断"}
                        operation="检查电脑后台"
                        checkHealth(state)
                    }
                }catch(error:Exception){
                    if(!active(run))break
                    val retired=retireCurrent(run)
                    val problem=if(error is ConnectionFailure||error is IllegalArgumentException&&operation=="检查连接配置")
                        ConnectionProblem("$operation：${error.message.orEmpty().take(180)}",true)
                        else ConnectionDiagnostics.describe(operation,error)
                    if(problem.permanent){publish(ConnectionState("error",problem.message),run);break}
                    attempt = minOf(attempt + 1, 5)
                    publish(ConnectionState("retry", problem.message), run)
                    if (!awaitRetirement(retired, run)) break
                    val deadline = SystemClock.elapsedRealtime() + retryDelayMillis(attempt)
                    publish(ConnectionState("retry", problem.message, retryAtMs = deadline), run)
                    try {
                        awaitRetryDeadline(deadline, active = { active(run) })
                    } catch (_: InterruptedException) {
                        break
                    }
                }
            }
        }, "codex-link-ssh")
        synchronized(gate) {
            if (!active(run)) return false
            worker = next
            next.start()
        }
        return true
    }

    private fun awaitRetirement(previous: CountDownLatch, run: Int): Boolean {
        val complete = try {
            previous.await(15, TimeUnit.SECONDS)
        } catch (_: InterruptedException) {
            return false
        }
        if (!complete) publish(ConnectionState("error", "旧连接仍在安全关闭，请稍后重新连接"), run)
        return complete && active(run)
    }
    private fun establish(context:Context,config:Profile,run:Int,operation:(String)->Unit){
        operation("检查连接配置");config.validateForConnection()
        val route=config.route
        operation("读取手机私钥")
        synchronized(HostConnection::class.java){
            if(Security.getProvider("BC") !is BouncyCastleProvider){Security.removeProvider("BC");Security.addProvider(BouncyCastleProvider())}
        }
        val jsch=JSch()
        val targetAlias=route.targetKeyAlias
        jsch.setHostKeyRepository(PinnedHosts(context){question->
            if(!active(run))false else{publish(ConnectionState("trust","核对首次连接的服务器指纹",question=question),run);question.await()&&active(run)}
        })
        if(route.privateKey.isNotBlank())try{jsch.addIdentity("codex-link-user",SshKeyInput.normalize(route.privateKey).toByteArray(),null,route.passphrase.takeIf{it.isNotEmpty()}?.toByteArray())}
            catch(_:Exception){throw ConnectionFailure("无法读取 SSH 私钥，请检查格式和口令")}
        fun open(endpoint:Endpoint,host:String=endpoint.host,port:Int=endpoint.port,alias:String=endpoint.identity):Session{
            check(active(run));val session=jsch.getSession(endpoint.user,host,port)
            session.setHostKeyAlias(alias);session.setConfig("StrictHostKeyChecking","yes")
            session.setConfig("PreferredAuthentications",listOfNotNull(
                "publickey".takeIf{route.privateKey.isNotBlank()},"password,keyboard-interactive".takeIf{endpoint.password.isNotEmpty()}).joinToString(","))
            if(endpoint.password.isNotEmpty())session.setPassword(endpoint.password)
            session.userInfo=object:UserInfo,UIKeyboardInteractive{
                override fun getPassword()=endpoint.password
                override fun getPassphrase()=route.passphrase
                override fun promptPassword(message:String?)=endpoint.password.isNotEmpty()
                override fun promptPassphrase(message:String?)=route.passphrase.isNotEmpty()
                override fun promptYesNo(message:String?)=false
                override fun showMessage(message:String?){}
                override fun promptKeyboardInteractive(destination:String?,name:String?,instruction:String?,prompt:Array<out String>?,echo:BooleanArray?):Array<String>?=
                    if(endpoint.password.isNotEmpty()&&prompt?.size==1)arrayOf(endpoint.password) else null
            }
            session.setServerAliveInterval(15000);session.setServerAliveCountMax(2)
            // Register before connect, so cancellation also closes a pending handshake.
            synchronized(gate){check(active(run));if(alias==targetAlias)target=session else jump=session}
            try{session.connect(20000);check(active(run));return session}catch(error:Exception){session.disconnect();throw error}
        }
        val destination=if(route.useJump){
            operation("连接 ${route.label} 跳板")
            publish(ConnectionState("connecting","正在连接 ${route.label} 跳板"),run)
            val hop=open(route.jump)
            val port=hop.setPortForwardingL("127.0.0.1",0,route.target.host,route.target.port)
            operation("连接 ${config.label}")
            publish(ConnectionState("connecting","正在连接 ${config.label}"),run)
            open(route.target,"127.0.0.1",port,targetAlias)
        }else{operation("直连目标电脑");publish(ConnectionState("connecting","正在直连 ${config.label}"),run);open(route.target,alias=targetAlias)}
        if(!route.preinstalled){
            if(config.gatewayIdentity.isNotEmpty()){
                operation("核对电脑身份")
                val code="import hashlib,os;from pathlib import Path;print(hashlib.sha256((Path('/etc/machine-id').read_text().strip()+':'+str(os.getuid())).encode()).hexdigest()[:20])"
                if(exec(destination,"python3 -I -c ${quote(code)}",15,run).trim()!=config.gatewayIdentity)
                    throw ConnectionFailure("此 SSH 入口指向的电脑或账户与配对记录不一致")
            }
            operation("校验电脑连接组件")
            publish(ConnectionState("installing","正在校验电脑端连接组件"),run)
            install(context,destination,run)
        }
        operation(if(route.preinstalled)"连接预装网关" else "启动电脑后台")
        publish(ConnectionState("starting","正在接入原生 Codex App"),run)
        // A direct WebView redeems its own ticket; redeeming the same device would revoke the native session.
        val nativeDevice = if (workspace) device else "$device-native"
        val data=ensure(destination,run,config,nativeDevice)
        val forward=LoopbackForward(destination,data.getInt("port"))
        synchronized(gate){if(!active(run)){forward.close();throw IllegalStateException("连接已取消")};webForward=forward}
        val local=forward.port
        val origin="http://127.0.0.1:$local"
        operation("核验网关主机")
        val authenticated=forward.lease().use{authenticateGateway(origin,data,config.gatewayIdentity)}
        synchronized(gate){
            check(active(run)&&webForward===forward){"连接已变化"}
            remoteCookie=authenticated.cookie
        }
        publish(ConnectionState("connected","已连接 ${config.label} · ${route.label}",origin,data.getString("instance"),
            transport=UUID.randomUUID().toString(),verifiedHost=authenticated.hostId),run)
    }
    private fun ensure(session:Session,run:Int,config:Profile,deviceId:String=device):JSONObject{
        val command=if(config.route.preinstalled){
            require(deviceId.matches(Regex("[a-zA-Z0-9_-]{1,68}"))){"设备标识格式无效"}
            "codex-link-ticket --device android-$deviceId"
        }else "python3 -I \"\$HOME/.local/share/codex-link-public/current/server/service.py\" ensure --device ${quote(deviceId)}"
        val result=exec(session,command,40,run)
        val data=try{JSONObject(result.trim())}catch(_:Exception){throw ConnectionFailure("电脑端连接组件返回格式无效")}
        if(data.has("error"))throw ConnectionFailure("电脑端连接组件启动失败，请检查其运行状态")
        require(data.getInt("protocol")==2&&data.getString("host")=="127.0.0.1"&&data.getInt("port") in 1..65535){"电脑端连接协议不匹配"}
        require(data.getString("ticket").matches(Regex("[A-Za-z0-9_-]{43}"))&&data.getString("instance").matches(Regex("[0-9a-f-]{36}"))){"电脑端连接校验无效"}
        return data
    }
    private data class GatewayAuth(val cookie:String,val hostId:String)

    private fun authenticateGateway(origin:String,data:JSONObject,expectedHost:String):GatewayAuth{
        fun connection(path:String)= (URL(origin+path).openConnection(Proxy.NO_PROXY) as HttpURLConnection).apply{
            instanceFollowRedirects=false
            connectTimeout=10_000
            readTimeout=12_000
            useCaches=false
            setRequestProperty("Connection","close")
        }
        val boot=connection("/api/open")
        val key=try{
            val body=JSONObject().put("ticket",data.getString("ticket"))
                .put("instance",data.getString("instance")).toString().toByteArray(Charsets.UTF_8)
            boot.requestMethod="POST";boot.doOutput=true;boot.setFixedLengthStreamingMode(body.size)
            boot.setRequestProperty("Origin",origin)
            boot.setRequestProperty("Content-Type","application/json")
            boot.outputStream.use{it.write(body)}
            if(boot.responseCode!=303)throw ConnectionFailure("电脑端会话认证未通过")
            val matches=boot.headerFields.entries.filter{it.key.equals("Set-Cookie",true)}.flatMap{it.value}
                .mapNotNull{Regex("^codex_link_session=([A-Za-z0-9_-]{43})(?:;|$)").find(it)?.groupValues?.get(1)}
            matches.singleOrNull()?:throw ConnectionFailure("电脑端会话认证响应无效")
        }finally{boot.disconnect()}
        val check=connection("/api/session")
        try{
            check.setRequestProperty("Cookie","codex_link_session=$key")
            if(check.responseCode!=200)throw ConnectionFailure("网关会话无法核验")
            val value=check.inputStream.use{input->
                val bytes=ByteArray(8193)
                var size=0
                while(size<bytes.size){
                    val count=input.read(bytes,size,bytes.size-size)
                    if(count<0)break
                    size+=count
                }
                if(size==bytes.size)throw ConnectionFailure("网关身份响应过大")
                JSONObject(String(bytes,0,size,Charsets.UTF_8))
            }
            val hostId=value.getJSONObject("host").getString("id")
            if(!hostId.matches(Regex("[a-f0-9]{20,64}")) ||
                expectedHost.isNotEmpty() && expectedHost!=hostId ||
                value.getString("instance")!=data.getString("instance"))
                throw ConnectionFailure("此连接方式的网关标识与同一电脑的配对记录不一致")
            return GatewayAuth(key,hostId)
        }finally{check.disconnect()}
    }
    fun bootstrap(expected:ConnectionState,callback:(Result<Bootstrap>)->Unit){
        val run=expected.generation;val session=target
        Thread({val result=runCatching{
            check(active(run)&&session!=null&&session===target&&session.isConnected&&state.stage=="connected"&&state.url==expected.url&&state.transport==expected.transport){"连接已变化"}
            val data=ensure(session!!,run,profile?:throw ConnectionFailure("缺少主机配置"))
            check(data.getString("instance")==expected.instance&&active(run)&&session===target&&session.isConnected&&state.stage=="connected"&&state.url==expected.url&&state.transport==expected.transport){"电脑端已更新，请重新连接"}
            Bootstrap(expected.url!!,data.getString("ticket"),data.getString("instance"),run,expected.transport)
        };main.post{if(active(run))callback(result)}},"codex-link-page").start()
    }
    fun valid(proof:Bootstrap)=active(proof.generation)&&state.stage=="connected"&&state.url==proof.url&&state.transport==proof.transport&&target?.isConnected==true
    fun pageLease(transport:String):java.io.Closeable=synchronized(gate){
        check(state.stage=="connected"&&state.transport==transport&&target?.isConnected==true)
        webForward!!.lease()
    }
    fun route(expectedHost: String? = null):WorkspaceRoute?=synchronized(gate){
        val forward=webForward ?: return@synchronized null
        val cookie=remoteCookie ?: return@synchronized null
        if(state.stage!="connected"||target?.isConnected!=true||
            expectedHost!=null&&expectedHost!=state.verifiedHost)return@synchronized null
        WorkspaceRoute(forward.port,cookie,forward.lease())
    }
    fun siteCarrier():SiteCarrier?=synchronized(gate){
        val peer=webForward?.activePeer()?:return@synchronized null
        val host=state.verifiedHost?:return@synchronized null
        val route=route()?:return@synchronized null
        SiteCarrier(route,peer,host,state.transport,checkNotNull(profile).id)
    }
    fun sitePreviewTarget():SitePreviewTarget?{
        val carrier=siteCarrier()?:return null
        try{return SitePreviewTarget(carrier,LoopbackForward(carrier.peer))}
        catch(error:Exception){carrier.route.close();throw error}
    }
    fun expire(cookie:String){
        synchronized(gate){
            if(remoteCookie==cookie){
                remoteCookie=null
                worker?.interrupt()
            }
        }
    }
    private fun checkHealth(expected:ConnectionState){
        // File I/O has its own read deadline and the SSH sessions have keepalives.
        // A short HTTP health deadline behind a large response can otherwise
        // mistake normal tunnel backpressure for a lost connection.
        if(FileDownloads.running){check(target?.isConnected==true&&(jump==null||jump?.isConnected==true));return}
        val request=URL("${expected.url}/health").openConnection(Proxy.NO_PROXY) as HttpURLConnection
        try{request.connectTimeout=4000;request.readTimeout=4000;request.instanceFollowRedirects=false;request.useCaches=false
            check(request.responseCode==200)
            val response=request.inputStream.bufferedReader().use{reader->
                val text=StringBuilder();val buffer=CharArray(1024)
                while(true){val size=reader.read(buffer);if(size<0)break;text.append(buffer,0,size);check(text.length<=8192)}
                JSONObject(text.toString())}
            check(response.getString("instance")==expected.instance&&response.getInt("protocol")==2)
        }finally{request.disconnect()}
    }
    private fun install(context:Context,session:Session,run:Int){
        val checksum=context.assets.open("backend.sha256").bufferedReader().use{it.readText().trim()}
        require(checksum.matches(Regex("[a-f0-9]{64}")))
        val component=JSONObject(context.assets.open("backend-info.json").bufferedReader().use{it.readText()}).getString("version")
        require(component.matches(Regex("[0-9]+\\.[0-9]+\\.[0-9]+")))
        val check=context.assets.open("check_backend.py").bufferedReader().use{it.readText()}
            .replace("print(check())","print(check(minimum='$component', client=${BuildConfig.VERSION_CODE}))")
        when(exec(session,"python3 -I -c ${quote(check)}",15,run).trim()){
            "ready"->return
            "install"->Unit
            else->throw ConnectionFailure("电脑端组件需要更新的手机客户端，或组件校验未通过；已保留电脑端版本")
        }
        val temporary=exec(session,"umask 077; mktemp -d /tmp/codex-link.XXXXXXXX",10,run).trim()
        require(temporary.matches(Regex("/tmp/codex-link\\.[A-Za-z0-9]{8}")))
        try{
            val sftp=session.openChannel("sftp") as ChannelSftp
            try{sftp.connect(15000);for(name in listOf("backend.zip","install_backend.py")){
                check(active(run));context.assets.open(name).use{sftp.put(it,"$temporary/$name")};sftp.chmod(384,"$temporary/$name")
            }}finally{sftp.disconnect()}
            exec(session,"python3 -I ${quote("$temporary/install_backend.py")} ${quote("$temporary/backend.zip")} --sha256 $checksum",50,run)
        }finally{if(session.isConnected)runCatching{exec(session,"rm -f ${quote("$temporary/backend.zip")} ${quote("$temporary/install_backend.py")}; rmdir ${quote(temporary)}",10,run)}}
    }
    private fun exec(session:Session,command:String,seconds:Int,run:Int):String{
        val channel=session.openChannel("exec") as ChannelExec
        channel.setCommand(command);channel.setErrStream(object:java.io.OutputStream(){override fun write(value:Int){}})
        val input=channel.inputStream;val output=ByteArrayOutputStream();val buffer=ByteArray(4096)
        val deadline=System.nanoTime()+TimeUnit.SECONDS.toNanos(seconds.toLong())
        try{channel.connect(15000)
            while(true){while(input.available()>0){val size=input.read(buffer);if(size<0)break;output.write(buffer,0,size);check(output.size()<=65536){"电脑端响应过大"}}
                if(channel.isClosed&&input.available()==0)break
                check(active(run));check(System.nanoTime()<deadline){"电脑端操作超时"};Thread.sleep(30)}
            if(channel.exitStatus!=0)throw ConnectionFailure("电脑端操作失败，请检查 Python 3 和原生 Codex App 是否可用")
            return output.toString("UTF-8")
        }finally{channel.disconnect()}
    }
    internal fun quote(value:String)="'"+value.replace("'","'\"'\"'")+"'"
}

object HostPins{
    fun fingerprint(key:ByteArray)="SHA256:"+Base64.getEncoder().withoutPadding().encodeToString(MessageDigest.getInstance("SHA-256").digest(key))
}
internal fun rememberedHostPins(context: Context) =
    context.getSharedPreferences("codex-link-host-pins", Context.MODE_PRIVATE)

private class PinnedHosts(context:Context,val trust:(TrustQuestion)->Boolean):HostKeyRepository{
    private val store = ProfileStore(context)
    override fun check(host:String,key:ByteArray):Int{
        val fingerprint=HostPins.fingerprint(key)
        store.savedHostPin(host)?.let{return if(it==fingerprint)HostKeyRepository.OK else HostKeyRepository.CHANGED}
        if(!trust(TrustQuestion(host,fingerprint)))return HostKeyRepository.NOT_INCLUDED
        return if(store.rememberHostPin(host,fingerprint))HostKeyRepository.OK else HostKeyRepository.NOT_INCLUDED
    }
    override fun add(hostkey:HostKey?,ui:UserInfo?){}
    override fun remove(host:String?,type:String?){}
    override fun remove(host:String?,type:String?,key:ByteArray?){}
    override fun getKnownHostsRepositoryID()="Codex Link verified host pins"
    override fun getHostKey():Array<HostKey> = emptyArray()
    override fun getHostKey(host:String?,type:String?):Array<HostKey> = emptyArray()
}
