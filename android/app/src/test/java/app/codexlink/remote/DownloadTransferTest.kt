package app.codexlink.remote

import org.junit.Assert.*
import org.junit.Test
import java.io.Closeable
import java.io.IOException
import java.io.OutputStream
import java.io.RandomAccessFile
import java.net.InetAddress
import java.net.ServerSocket
import java.nio.file.Files
import java.security.MessageDigest
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicBoolean

class DownloadTransferTest {
    private val tag = "\"" + "a".repeat(32) + "\""
    private val source = "/api/media?download=1"
    private val size = RESUMABLE_FILE_BYTES + 257
    private val split = 768 * 1024
    private val block = ByteArray(64 * 1024) { index -> (index % 251).toByte() }

    @Test fun interruptedDownloadWritesOnlyTheMissingSuffixOnTheNextConnection() {
        val ranges = CopyOnWriteArrayList<String>()
        val interrupted = AtomicBoolean(false)
        val expected = MessageDigest.getInstance("SHA-256")
        writeChunks(size) { bytes, length -> expected.update(bytes, 0, length) }
        val reference = expected.digest().hex()
        Fixture { request, output ->
            if (request.headers["cookie"] != "codex_link_session=fixture") {
                respond(output, "401 Unauthorized")
            } else if (request.method == "HEAD") {
                if (request.target.endsWith("&checksum=1"))
                    respond(output, "200 OK", "X-Content-SHA256" to reference, "ETag" to tag)
                else respond(output, "200 OK", "Content-Length" to size.toString(),
                    "X-Codex-Link-Resumable" to "1", "ETag" to tag)
            } else if (request.headers["if-match"] != tag) {
                respond(output, "412 Precondition Failed")
            } else {
                val range = request.headers.getValue("range")
                ranges.add(range)
                val offset = range.removePrefix("bytes=").removeSuffix("-").toLong()
                respond(output, "206 Partial Content", "Content-Range" to "bytes $offset-${size-1}/$size",
                    "Content-Length" to (size - offset).toString(), "ETag" to tag)
                val count = if (interrupted.getAndSet(true)) size - offset else split.toLong()
                writeChunks(count) { bytes, length -> output.write(bytes, 0, length) }
            }
        }.use { fixture ->
            val path = Files.createTempFile("codex-resume-test", ".part")
            try {
                fun connect() = fixture.client(source)
                val file = connect().inspect()
                assertTrue(file.resumable)
                var written = 0L
                fun copy() = RandomAccessFile(path.toFile(), "rw").use { part ->
                    part.seek(written)
                    connect().copyRange(file, written) { buffer, count ->
                        part.write(buffer, 0, count)
                        written += count
                    }
                }
                val failure = assertThrows(DownloadIssue::class.java) { copy() }
                assertTrue(failure.retryable)
                assertEquals(split.toLong(), Files.size(path))
                copy()
                assertEquals(size, Files.size(path))
                val actual = MessageDigest.getInstance("SHA-256")
                Files.newInputStream(path).use { stream ->
                    val buffer = ByteArray(block.size)
                    while (true) {
                        val count = stream.read(buffer)
                        if (count < 0) break
                        actual.update(buffer, 0, count)
                    }
                }
                assertEquals(connect().checksum(file), actual.digest().hex())
                assertEquals(listOf("bytes=0-", "bytes=$split-"), ranges)
            } finally {
                Files.deleteIfExists(path)
            }
        }
    }

    @Test fun neverWritesWhenServerFallsBackToTheFullFileOrReportsTheWrongOffset() {
        val fallback = AtomicBoolean(true)
        Fixture { _, output ->
            val status = if (fallback.getAndSet(false)) "200 OK" else "206 Partial Content"
            respond(output, status, "ETag" to tag, "Content-Range" to "bytes 0-0/$size", "Content-Length" to "1")
            output.write(4)
        }.use { fixture ->
            val http = fixture.client(source)
            val file = DownloadFile(size, tag, true)
            repeat(2) {
                val failure = assertThrows(DownloadIssue::class.java) {
                    http.copyRange(file, size - 1) { _, _ -> fail("Invalid response reached the writer") }
                }
                assertFalse(failure.retryable)
            }
        }
    }

    private fun writeChunks(size: Long, write: (ByteArray, Int) -> Unit) {
        var remaining = size
        while (remaining > 0) {
            val count = minOf(remaining, block.size.toLong()).toInt()
            write(block, count)
            remaining -= count
        }
    }

    private fun ByteArray.hex() = joinToString("") { "%02x".format(it) }

    private fun respond(output: OutputStream, status: String, vararg headers: Pair<String, String>) {
        val head = buildString {
            append("HTTP/1.1 $status\r\nConnection: close\r\n")
            for ((key, value) in headers) append("$key: $value\r\n")
            append("\r\n")
        }
        output.write(head.toByteArray())
    }

    private data class Request(val method: String, val target: String, val headers: Map<String, String>)

    private class Fixture(serve: (Request, OutputStream) -> Unit) : Closeable {
        private val listener = ServerSocket(0, 8, InetAddress.getByName("127.0.0.1"))
        private val worker = Thread({
            while (!listener.isClosed) {
                val connection = try { listener.accept() } catch (_: IOException) { break }
                connection.use { socket ->
                    socket.soTimeout = 5000
                    try {
                        val input = socket.getInputStream().bufferedReader()
                        val (method, target) = input.readLine().split(" ")
                        val headers = mutableMapOf<String, String>()
                        while (true) {
                            val line = input.readLine()
                            if (line.isNullOrEmpty()) break
                            headers[line.substringBefore(':').lowercase()] = line.substringAfter(':').trim()
                        }
                        serve(Request(method, target, headers), socket.getOutputStream())
                    } catch (_: IOException) {
                        // A deliberately rejected response can be closed early by the client.
                    }
                }
            }
        }, "download-transfer-test").apply { isDaemon = true; start() }

        fun client(target: String) = DownloadHttp(listener.localPort, target, "fixture", {})
        override fun close() { listener.close(); worker.join(6000) }
    }
}
