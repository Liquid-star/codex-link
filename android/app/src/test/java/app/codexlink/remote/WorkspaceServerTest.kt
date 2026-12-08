package app.codexlink.remote

import org.junit.Assert.*
import org.junit.Test
import java.io.Closeable
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

private val fixtureThread = "11111111-1111-4111-8111-111111111111"
private val fixtureOfficeKey = "a".repeat(43)
private val fixtureWinKey = "b".repeat(43)

class WorkspaceServerTest {
    @Test fun disabledComputerIsOmittedAndAnOldLinkOpensAnEnabledComputer() {
        fixture { hub, office, windows ->
            office.disabled=true
            val proof=hub.ticket()
            val opened=request(hub.port,"/api/open",
                "ticket=${proof.ticket}&instance=${proof.instance}&linkHost=computer&thread=$fixtureThread",
                mapOf("Content-Type" to "application/x-www-form-urlencoded"))
            assertEquals(303,opened.status)
            assertEquals("/?linkHost=win",opened.headers["location"])
            val auth=mapOf("Cookie" to opened.headers.getValue("set-cookie").substringBefore(';'))
            val catalog=request(hub.port,"/workspace/hosts",headers=auth)
            assertEquals(200,catalog.status)
            assertTrue(catalog.text.contains(""""primary":"computer""""))
            assertFalse(catalog.text.contains(""""id":"computer""""))
            assertTrue(catalog.text.contains(""""id":"win""""))
            assertEquals(400,request(hub.port,"/api/threads?linkHost=computer",headers=auth).status)
            assertTrue(office.requests.isEmpty())
            assertEquals(200,request(hub.port,"/api/threads?linkHost=win",headers=auth).status)
            assertEquals(1,windows.requests.size)
        }
    }

    @Test fun authenticatesTheWorkspaceAndRoutesDuplicateThreadIdsByHost() {
        fixture { hub, office, windows ->
            assertEquals(401, request(hub.port, "/workspace/hosts").status)
            val login = hub.ticket()
            val form = "ticket=${login.ticket}&instance=${login.instance}&linkHost=win&thread=$fixtureThread"
            val headers = mapOf("Content-Type" to "application/x-www-form-urlencoded")
            val opened = request(hub.port, "/api/open", form, headers)
            assertEquals(303, opened.status)
            assertEquals("/?linkHost=win&thread=$fixtureThread", opened.headers["location"])
            assertEquals(401, request(hub.port, "/api/open", form, headers).status)
            val auth = mapOf("Cookie" to opened.headers.getValue("set-cookie").substringBefore(';'))
            val catalog = request(hub.port, "/workspace/hosts", headers = auth)
            assertTrue(catalog.text.contains("computer") && catalog.text.contains("Windows"))
            assertEquals("There is only bundled code here.", request(hub.port, "/", headers = auth).text)
            val officeView = request(hub.port, "/api/view/$fixtureThread?linkHost=computer", headers = auth)
            val windowsView = request(hub.port, "/api/view/$fixtureThread?linkHost=win", headers = auth)
            assertEquals(200, officeView.status)
            assertEquals(200, windowsView.status)
            assertTrue(officeView.text.contains("computer"))
            assertTrue(windowsView.text.contains("win"))
            assertEquals("/api/view/$fixtureThread", office.requests.single().path)
            assertEquals("/api/view/$fixtureThread", windows.requests.single().path)
            assertEquals("codex_link_session=$fixtureOfficeKey", office.requests.single().headers["cookie"])
            assertEquals("codex_link_session=$fixtureWinKey", windows.requests.single().headers["cookie"])
            assertNull(windowsView.headers["set-cookie"])
            assertEquals(400, request(hub.port, "/api/threads?linkHost=win&linkHost=computer", headers=auth).status)
            assertEquals(403, request(hub.port, "/api/threads?linkHost=win",
                headers=auth+("Origin" to "https://not-the-workspace.invalid")).status)
        }
    }

    @Test fun respectsReadOnlyAndOfflineHostsWhileStreamingTheOtherHost() {
        fixture { hub, office, windows ->
            val auth = signIn(hub)
            val mutation = auth + mapOf("Origin" to hub.origin, "Content-Type" to "application/json",
                "X-CSRF-Token" to "office-csrf")
            assertEquals(403, request(hub.port, "/api/action?linkHost=win", "{}", mutation).status)
            assertTrue(windows.requests.isEmpty())
            assertEquals(200, request(hub.port, "/api/action?linkHost=computer", "{}", mutation).status)
            assertEquals("http://127.0.0.1:${office.port}", office.requests.last().headers["origin"])
            assertEquals("office-csrf", office.requests.last().headers["x-csrf-token"])
            windows.online = false
            assertEquals(503, request(hub.port, "/api/threads?linkHost=win", headers=auth).status)
            val result = request(hub.port, "/api/media?linkHost=computer&path=%E6%96%87%20A.pdf",
                headers = auth+("Range" to "bytes=0-3"))
            assertEquals(206, result.status)
            assertEquals("part", result.text)
            assertEquals("bytes 0-3/100", result.headers["content-range"])
            assertEquals("/api/media?path=%E6%96%87%20A.pdf", office.requests.last().path)
            assertEquals("bytes=0-3", office.requests.last().headers["range"])
            assertEquals(200, request(hub.port, "/api/threads?linkHost=computer",headers=auth).status)
        }
    }

    @Test fun lostMutationAcknowledgementIsReportedWithoutReplay() {
        fixture { hub, office, _ ->
            val auth = signIn(hub)
            office.dropAck = true
            val post = request(hub.port, "/api/action?linkHost=computer", "{}",
                auth+mapOf("Origin" to hub.origin,"Content-Type" to "application/json"))
            assertEquals(503, post.status)
            assertTrue(post.text.contains("delivery_uncertain"))
            assertEquals(1, office.requests.count { it.path=="/api/action" })
        }
    }

    @Test fun closesTheUpstreamEventStreamWhenThePageLeaves() {
        fixture { hub, office, _ ->
            val auth=signIn(hub).getValue("Cookie")
            Socket("127.0.0.1",hub.port).use{socket->
                socket.soTimeout=4000
                socket.getOutputStream().apply{
                    write(("GET /api/events?linkHost=computer HTTP/1.1\r\nHost: 127.0.0.1:${hub.port}\r\n"+
                        "Cookie: $auth\r\nLast-Event-ID: 41\r\n\r\n").toByteArray())
                    flush()
                }
                val stream=socket.getInputStream().bufferedReader()
                assertTrue(stream.readLine().startsWith("HTTP/1.1 200"))
                while(stream.readLine().isNotEmpty()) Unit
                assertEquals("data: fixture",stream.readLine())
                assertEquals("41",office.requests.single().headers["last-event-id"])
            }
            assertTrue(office.eventClosed.await(2,TimeUnit.SECONDS))
        }
    }

    @Test fun forwardsDownloadChecksumAndFiveGiBLengthOnHead() {
        fixture { hub, _, _ ->
            val headers = signIn(hub)
            val connection = java.net.URL("http://127.0.0.1:${hub.port}/api/media?linkHost=win&large=1")
                .openConnection(java.net.Proxy.NO_PROXY) as java.net.HttpURLConnection
            try {
                connection.requestMethod = "HEAD"
                connection.readTimeout = 8000
                headers.forEach { (name, value) -> connection.setRequestProperty(name, value) }
                assertEquals(200, connection.responseCode)
                assertEquals(5L * 1024 * 1024 * 1024, connection.contentLengthLong)
                assertEquals("1", connection.getHeaderField("X-Content-SHA256-Pending"))
                assertEquals("\"fixture\"", connection.getHeaderField("ETag"))
            } finally {
                connection.disconnect()
            }
        }
    }

    private fun signIn(hub: WorkspaceServer): Map<String,String> {
        val proof=hub.ticket()
        val result=request(hub.port,"/api/open","ticket=${proof.ticket}&instance=${proof.instance}",
            mapOf("Content-Type" to "application/x-www-form-urlencoded"))
        assertEquals(303,result.status)
        return mapOf("Cookie" to result.headers.getValue("set-cookie").substringBefore(';'))
    }

    private fun fixture(run:(WorkspaceServer, TestEndpoint, TestEndpoint)->Unit){
        TestEndpoint("computer","computer",fixtureOfficeKey).use{office->
            TestEndpoint("win","Windows",fixtureWinKey,true).use{windows->
                WorkspaceServer(listOf(office,windows)){name->
                    if(name=="index.html")"There is only bundled code here.".toByteArray() else null
                }.use{hub->run(hub,office,windows)}
            }
        }
    }

    private fun request(port:Int,path:String,body:String?=null,headers:Map<String,String> = emptyMap()): Response {
        Socket("127.0.0.1",port).use{socket->
            socket.soTimeout=8000
            val upstream=socket.getOutputStream()
            val text=buildString{
                append(if(body==null)"GET" else "POST").append(" $path HTTP/1.1\r\n")
                append("Host: 127.0.0.1:$port\r\n")
                headers.forEach{(key,value)->append("$key: $value\r\n")}
                if(body!=null)append("Content-Length: ${body.toByteArray().size}\r\n")
                append("\r\n")
                if(body!=null)append(body)
            }
            upstream.write(text.toByteArray())
            upstream.flush()
            val data=socket.getInputStream().readBytes().toString(Charsets.UTF_8)
            val header=data.substringBefore("\r\n\r\n").split("\r\n")
            check(header.first().startsWith("HTTP/1.1")){data.take(80)}
            return Response(header.first().split(" ")[1].toInt(),header.drop(1)
                .associate{it.substringBefore(':').lowercase() to it.substringAfter(':').trim()},data.substringAfter("\r\n\r\n"))
        }
    }

    private data class Response(val status:Int,val headers:Map<String,String>, val text:String)

    private data class Seen(val path:String,val headers:Map<String,String>)
    private class TestEndpoint(override val id:String,override val label:String,private val privateCookie:String,
                               override val readOnly:Boolean=false):WorkspaceEndpoint,Closeable{
        private val listener=ServerSocket(0,8,InetAddress.getByName("127.0.0.1"))
        val port get()=listener.localPort
        val requests=CopyOnWriteArrayList<Seen>()
        val eventClosed=CountDownLatch(1)
        @Volatile var online=true
        @Volatile var disabled=false
        @Volatile var dropAck=false
        private val thread=Thread({
            while(!listener.isClosed){
                val socket=runCatching{listener.accept()}.getOrNull()?:break
                socket.use { client ->
                    client.soTimeout=5000
                    val input=client.getInputStream().bufferedReader()
                    val (method, path) = input.readLine().split(" ")
                    val headers=linkedMapOf<String,String>()
                    while(true){
                        val line=input.readLine()
                        if(line.isNullOrEmpty())break
                        headers[line.substringBefore(':').lowercase()]=line.substringAfter(':').trim()
                    }
                    repeat(headers["content-length"]?.toInt()?:0){input.read()}
                    requests.add(Seen(path,headers))
                    if(dropAck&&path=="/api/action")return@use
                    if(path=="/api/events"){
                        client.getOutputStream().apply{
                            write("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\ndata: fixture\n\n".toByteArray())
                            flush()
                        }
                        if(runCatching{input.read()}.getOrNull()==-1)eventClosed.countDown()
                        return@use
                    }
                    if (method == "HEAD" && path == "/api/media?large=1") {
                        client.getOutputStream().apply {
                            write(("HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n" +
                                "Content-Length: 5368709120\r\nETag: \"fixture\"\r\n" +
                                "X-Content-SHA256-Pending: 1\r\n\r\n").toByteArray())
                            flush()
                        }
                        return@use
                    }
                    val media=path.startsWith("/api/media?")
                    val data=if(media)"part" else """{"host":"$id","thread":"$fixtureThread"}"""
                    val status=if(media)"206 Partial Content" else "200 OK"
                    val mime=if(media)"application/octet-stream" else "application/json"
                    val length=data.toByteArray().size
                    val extra=if(media)"Content-Range: bytes 0-3/100\r\n" else ""
                    client.getOutputStream().apply{
                        write(("HTTP/1.1 $status\r\nContent-Type: $mime\r\nContent-Length: $length\r\n"+
                            "Set-Cookie: discarded=fixture\r\n$extra\r\n$data").toByteArray());flush()
                    }
                }
            }
        },"workspace-fixture-$id").apply{isDaemon=true;start()}
        override fun status()=WorkspaceStatus(
            if(disabled)"disabled" else if(online)"online" else "offline","fixture-$id",null)
        override fun route()=if(online)WorkspaceRoute(port,privateCookie,Closeable{})else null
        override fun close(){listener.close();thread.join(6000)}
    }
}
