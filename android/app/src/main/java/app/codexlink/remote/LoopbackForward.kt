package app.codexlink.remote

import com.jcraft.jsch.ChannelDirectTCPIP
import com.jcraft.jsch.Session
import java.io.Closeable
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Semaphore
import java.util.concurrent.atomic.AtomicBoolean

/** The HTTP port belongs to this connector, independently of the SSH session.
 * Even an unexpected SSH disconnect cannot free a port while it has cookies. */
internal data class ForwardPeer(val session:Session,val port:Int)

class LoopbackForward internal constructor(initial:ForwardPeer):Closeable{
    constructor(session:Session,remotePort:Int):this(ForwardPeer(session,remotePort))
    private var peer:ForwardPeer?=initial
    @Volatile private var waitingPage:Pair<ByteArray,Boolean>?=null
    private val listener=ServerSocket().apply{
        reuseAddress=false;bind(InetSocketAddress(InetAddress.getByName("127.0.0.1"),0),24)
    }
    val port get()=listener.localPort
    private val closed=AtomicBoolean(false)
    private val sockets=ConcurrentHashMap.newKeySet<Socket>()
    private val slots=Semaphore(32)
    private val gate=Any()
    private var retiring=false
    private var leases=0
    init{
        Thread({while(!closed.get()){
            val socket=try{listener.accept()}catch(_:Exception){break}
            if(!slots.tryAcquire()){socket.close();continue}
            sockets.add(socket)
            Thread({forward(socket)},"codex-link-forward").start()
        }},"codex-link-listener").start()
    }
    fun lease():Closeable=synchronized(gate){
        check(!retiring&&!closed.get());leases++
        val released=AtomicBoolean(false)
        Closeable{if(released.compareAndSet(false,true))synchronized(gate){leases--;if(retiring&&leases==0)shutdown()}}
    }
    internal fun activePeer():ForwardPeer?=synchronized(gate){
        if(retiring||closed.get())null else peer?.takeIf{it.session.isConnected}
    }
    internal fun previewForward():LoopbackForward{
        return LoopbackForward(checkNotNull(activePeer()){"连接已变化，请重试"})
    }
    internal fun rebind(next:ForwardPeer?)=synchronized(gate){
        if(!retiring&&!closed.get()&&peer!=next){
            peer=next
            sockets.forEach{runCatching{it.close()}}
        }
    }
    internal fun waitPage(page:ByteArray,ended:Boolean=false){waitingPage=page to ended}
    private fun forward(socket:Socket){
        var channel:ChannelDirectTCPIP?=null
        try{
            val next=activePeer()
            if(next==null){
                val waiting=waitingPage
                val body=waiting?.first?:ByteArray(0)
                val status=if(waiting?.second==true)"410 Gone" else "503 Service Unavailable"
                val out=socket.getOutputStream()
                out.write(("HTTP/1.1 "+status+"\r\nContent-Type: text/html; charset=utf-8\r\n"+
                    "Cache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nContent-Length: "+body.size+
                    "\r\nConnection: close\r\n\r\n").toByteArray())
                out.write(body)
                return
            }
            val session=next.session
            // An HTTP client sends nothing while receiving a long download.
            // A request-input timeout would tear down a healthy response. HTTP
            // operations have their own deadlines; retirement closes this socket.
            socket.soTimeout=0
            channel=session.openChannel("direct-tcpip") as ChannelDirectTCPIP
            channel.setHost("127.0.0.1");channel.setPort(next.port)
            channel.setOrgIPAddress("127.0.0.1");channel.setOrgPort(socket.port)
            channel.setInputStream(socket.getInputStream());channel.setOutputStream(socket.getOutputStream())
            channel.connect(10000)
            // With an input stream JSch opens direct-tcpip asynchronously.
            val deadline=System.nanoTime()+11_000_000_000L
            while(!channel.isConnected&&!channel.isClosed&&session.isConnected&&!closed.get()&&System.nanoTime()<deadline)Thread.sleep(10)
            while(!closed.get()&&channel.isConnected&&!channel.isClosed&&session.isConnected)Thread.sleep(100)
        }catch(_:Exception){}finally{channel?.disconnect();runCatching{socket.close()};sockets.remove(socket);slots.release()}
    }
    override fun close(){synchronized(gate){retiring=true;if(leases==0)shutdown()}}
    private fun shutdown(){
        if(closed.compareAndSet(false,true)){listener.close();sockets.forEach{runCatching{it.close()}}}
    }
}
