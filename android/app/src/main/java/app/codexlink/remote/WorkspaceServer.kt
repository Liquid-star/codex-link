package app.codexlink.remote

import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.Closeable
import java.io.EOFException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.URI
import java.net.URLDecoder
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Base64
import java.util.Locale
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Semaphore

internal const val SESSION_COOKIE = "codex_link_session"
internal val HTML_FRAME_PATHS = setOf("/api/html-preview")
private const val MAX_BODY = 12 * 1024 * 1024
private val hostPattern = Regex("[a-z][a-z0-9_-]{0,39}")
private val threadPattern = Regex("[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
private val keyPattern = Regex("[A-Za-z0-9_-]{43}")
private val ascii = Charsets.ISO_8859_1

internal data class WorkspaceTicket(val ticket: String, val instance: String)
internal data class WorkspaceStatus(val status: String, val generation: String, val instance: String?)
internal class WorkspaceRoute(val port: Int, val cookie: String, val lease: Closeable) : Closeable {
    override fun close() = lease.close()
}
internal interface WorkspaceEndpoint {
    val id: String
    val label: String
    val readOnly: Boolean
    fun status(): WorkspaceStatus
    fun route(): WorkspaceRoute?
    fun expired(route: WorkspaceRoute) {}
}

/** One authenticated WebView origin. Each upstream has a separate native cookie and TCP lease. */
internal class WorkspaceServer(
    hosts: List<WorkspaceEndpoint>,
    private val asset: (String) -> ByteArray?
) : Closeable {
    private val endpoints = hosts.associateBy { it.id }
    private val primary = hosts.first().id
    init { require(endpoints.size == hosts.size && endpoints.keys.all(hostPattern::matches)) }

    private val listener = ServerSocket().apply {
        reuseAddress = false
        bind(InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0), 24)
    }
    val port = listener.localPort
    val origin = "http://127.0.0.1:$port"
    val instance: String = UUID.randomUUID().toString()
    private val gate = Any()
    private val sockets = ConcurrentHashMap.newKeySet<Socket>()
    private val slots = Semaphore(32)
    private val random = SecureRandom()
    private var retiring = false
    private var leases = 0
    private var proof: Pair<String, Long>? = null
    private var cookie: String? = null

    init {
        Thread(::accept, "codex-link-workspace").start()
    }

    fun ticket(): WorkspaceTicket = synchronized(gate) {
        check(!retiring)
        val value = secret()
        proof = value to (System.nanoTime() + 60_000_000_000L)
        WorkspaceTicket(value, instance)
    }

    fun lease(): Closeable = synchronized(gate) {
        check(!retiring)
        leases++
        var released = false
        Closeable {
            synchronized(gate) {
                if (!released) {
                    released = true
                    leases--
                    if (retiring && leases == 0) shutdown()
                }
            }
        }
    }

    private fun secret(): String =
        Base64.getUrlEncoder().withoutPadding().encodeToString(ByteArray(32).also(random::nextBytes))

    private fun accept() {
        while (!listener.isClosed) {
            val socket = try { listener.accept() } catch (_: Exception) { break }
            if (!slots.tryAcquire()) {
                socket.close()
                continue
            }
            val registered = synchronized(gate) { !retiring && sockets.add(socket) }
            if (!registered) {
                socket.close()
                slots.release()
                continue
            }
            Thread({
                try {
                    socket.soTimeout = 75_000
                    serve(BufferedInputStream(socket.getInputStream()), BufferedOutputStream(socket.getOutputStream()))
                } catch (_: Exception) {
                    // No body, credential or private remote data goes to diagnostics.
                } finally {
                    sockets.remove(socket)
                    runCatching { socket.close() }
                    slots.release()
                }
            }, "codex-link-workspace-request").start()
        }
    }

    private fun serve(input: InputStream, output: OutputStream) {
        val request = try {
            readHead(input)
        } catch (_: IllegalArgumentException) {
            error(output, 400, "invalid_request", "工作台请求格式无效")
            return
        }
        val parts = request.start.split(' ')
        val method = parts.getOrNull(0)
        val url = parts.getOrNull(1)?.let { runCatching { URI(it) }.getOrNull() }
        if (parts.size != 3 || method !in setOf("GET", "HEAD", "POST") || parts[2] != "HTTP/1.1" ||
            url == null || url.isAbsolute || url.rawAuthority != null || url.rawFragment != null ||
            !url.rawPath.startsWith('/')) {
            error(output, 400, "invalid_request", "工作台请求格式无效")
            return
        }
        val path = url.rawPath
        val opening = path == "/api/open" && method == "POST"
        val origins = request.values("origin")
        val originValid = when {
            opening -> origins.isEmpty() || origins == listOf(origin) || origins == listOf("null")
            method == "POST" -> origins == listOf(origin)
            else -> origins.isEmpty() || origins == listOf(origin)
        }
        if (request.values("host") != listOf("127.0.0.1:$port") || !originValid) {
            error(output, 403, "invalid_origin", "连接来源校验失败", method == "HEAD")
            return
        }
        if (request.values("transfer-encoding").isNotEmpty() || request.values("expect").isNotEmpty()) {
            error(output, 400, "invalid_body", "请求格式无效", method == "HEAD")
            return
        }
        if (opening) {
            openWorkspace(request, input, output)
            return
        }
        if (!isAuthenticated(request)) {
            error(output, 401, "workspace_login", "请通过 Codex Link 打开工作台", method == "HEAD")
            return
        }
        if (method != "POST") {
            if (path == "/workspace/hosts") {
                val entries = endpoints.values.mapNotNull { endpoint ->
                    val state = endpoint.status()
                    if (state.status == "disabled") return@mapNotNull null
                    """{"id":${json(endpoint.id)},"label":${json(endpoint.label)},"status":${json(state.status)},"readOnly":${endpoint.readOnly},"generation":${json(state.generation)},"instance":${json(state.instance)}}"""
                }
                reply(output, 200, """{"primary":${json(primary)},"hosts":[${entries.joinToString()}]}""".bytes(), head = method == "HEAD")
                return
            }
            if (serveAsset(path, output, method == "HEAD")) return
        }
        val api = if (method == "POST") path in writePaths else path in readPaths || itemPath.matches(path)
        if (!api) {
            error(output, 404, "not_found", "工作台接口不存在", method == "HEAD")
            return
        }
        if (method == "GET" && path in HTML_FRAME_PATHS &&
            (request.values("sec-fetch-dest") !in listOf(emptyList(), listOf("iframe")) ||
                request.values("sec-fetch-site") !in listOf(emptyList(), listOf("same-origin")))) {
            error(output, 403, "html_preview_frame", "请从会话内打开 HTML 预览。")
            return
        }
        val query = runCatching { fields(url.rawQuery) }.getOrNull()
        val id = query?.filter { it.first == "linkHost" }?.singleOrNull()?.second
        val endpoint = endpoints[id]?.takeUnless { it.status().status == "disabled" }
        if (endpoint == null || query == null) {
            error(output, 400, "workspace_host", "请选择该会话所属的主机", method == "HEAD")
            return
        }
        if (endpoint.readOnly && method == "POST") {
            error(output, 403, "pilot_read_only", "这台主机当前开放会话阅读")
            return
        }
        val length = if (method == "POST") request.length(if (path == "/api/action") 524_288 else MAX_BODY) else 0
        if (length == null) {
            error(output, 400, "invalid_body", "请求格式或大小无效")
            return
        }
        val route = endpoint.route()
        if (route == null) {
            error(output, 503, "workspace_offline", "这台主机暂时不可用", method == "HEAD")
            return
        }
        val forwardedQuery = query.filter { it.first != "linkHost" }.joinToString("&") { it.third }
        val target = path + if (forwardedQuery.isEmpty()) "" else "?$forwardedQuery"
        route.use { proxy(endpoint, route, method!!, path, target, request, length, input, output) }
    }

    private fun openWorkspace(request: Head, input: InputStream, output: OutputStream) {
        val length = request.length(4096)
        if (length == null || request.value("content-type")?.substringBefore(';') != "application/x-www-form-urlencoded") {
            error(output, 400, "invalid_body", "工作台认证格式无效")
            return
        }
        val values = runCatching { fields(input.readExactly(length).toString(Charsets.UTF_8)) }.getOrNull()
        fun value(key: String) = values?.filter { it.first == key }?.singleOrNull()?.second
        val ticket = value("ticket")
        val requestedInstance = value("instance")
        val session = synchronized(gate) {
            val existing = proof
            if (!retiring && existing != null && System.nanoTime() < existing.second &&
                equal(ticket, existing.first) && requestedInstance == instance) {
                proof = null
                secret().also { cookie = it }
            } else null
        }
        if (session == null) {
            error(output, 401, "invalid_ticket", "工作台认证已过期，请重新连接")
            return
        }
        val desired = value("linkHost")?.takeIf { endpoints[it]?.status()?.status?.let { state -> state != "disabled" } == true }
        val selected = desired ?: endpoints.values.firstOrNull { it.status().status != "disabled" }?.id ?: primary
        val thread = value("thread")?.takeIf { desired != null && threadPattern.matches(it) }
        val target = "/?linkHost=$selected" + if (thread == null) "" else "&thread=$thread"
        reply(output, 303, ByteArray(0), "text/plain", extra = listOf(
            "Location" to target, "Set-Cookie" to "$SESSION_COOKIE=$session; Path=/; HttpOnly; SameSite=Strict"
        ))
    }

    private fun isAuthenticated(request: Head): Boolean {
        val value = request.values("cookie").flatMap { it.split(';') }.map(String::trim)
            .filter { it.startsWith("$SESSION_COOKIE=") }.singleOrNull()?.substringAfter('=')
        return synchronized(gate) { !retiring && equal(value, cookie) }
    }

    private fun serveAsset(path: String, output: OutputStream, head: Boolean): Boolean {
        val name = if (path == "/") "index.html" else path.removePrefix("/")
        val type = assetType(name) ?: return false
        val data = asset(name) ?: return false
        reply(output, 200, data, type, head)
        return true
    }

    private fun proxy(
        endpoint: WorkspaceEndpoint, route: WorkspaceRoute, method: String, path: String,
        target: String, request: Head, length: Int, input: InputStream, output: OutputStream
    ) {
        var started = false
        try {
            Socket().use { upstream ->
                val registered = synchronized(gate) { !retiring && sockets.add(upstream) }
                if (!registered) throw EOFException()
                try {
                    upstream.connect(InetSocketAddress("127.0.0.1", route.port), 10_000)
                    upstream.soTimeout = 75_000
                    val targetOrigin = "127.0.0.1:${route.port}"
                    val requestHeaders = mutableListOf("Host" to targetOrigin,
                        "Cookie" to "$SESSION_COOKIE=${route.cookie}", "Connection" to "close")
                    for (name in requestFields) request.value(name)?.let { requestHeaders.add(name to it) }
                    if (method == "POST") {
                        requestHeaders.add("Origin" to "http://$targetOrigin")
                        requestHeaders.add("Content-Length" to length.toString())
                    }
                    val upstreamOutput = BufferedOutputStream(upstream.getOutputStream())
                    writeHead(upstreamOutput, "$method $target HTTP/1.1", requestHeaders)
                    if (length > 0) copy(input, upstreamOutput, length.toLong())
                    upstreamOutput.flush()
                    val upstreamInput = BufferedInputStream(upstream.getInputStream())
                    val received = readHead(upstreamInput)
                    val status = statusLine.matchEntire(received.start)?.groupValues?.get(1)?.toInt()
                    if (status == 401) endpoint.expired(route)
                    val type = received.value("content-type")?.substringBefore(';')?.lowercase(Locale.ROOT)
                    val htmlFrame = path in HTML_FRAME_PATHS && status == 200 && type == "text/html" &&
                        received.values("x-codex-link-preview") == listOf("isolated-html-v1")
                    val accepted = type == "application/json" ||
                        path == "/api/events" && type == "text/event-stream" ||
                        path in mediaPaths && type in mediaTypes || htmlFrame
                    val forwarded = received.headers.filterKeys(responseFields::contains)
                    if (status == null || status !in 200..299 && status !in 400..599 ||
                        !accepted || received.values("transfer-encoding").isNotEmpty() || forwarded.values.any { it.size != 1 }) {
                        error(output, 502, "workspace_response", "主机返回了不兼容的响应", method == "HEAD")
                        return
                    }
                    val rawLength = received.value("content-length")
                    val responseLength = rawLength?.toLongOrNull()
                    if ((rawLength != null && (responseLength == null || responseLength < 0)) ||
                        (htmlFrame && (responseLength == null || responseLength > MAX_HTML_RESPONSE ||
                            received.value("content-encoding") !in setOf(null, "identity")))) {
                        error(output, 502, "workspace_response", "主机返回了不兼容的响应", method == "HEAD")
                        return
                    }
                    writeHead(output, "HTTP/1.1 $status Response", responseHeaders(htmlFrame) +
                        forwarded.map { (name, value) -> name to value.single() })
                    output.flush()
                    started = true
                    if (method == "GET" && type == "text/event-stream") {
                        // A page switch can close WebView's socket between upstream events.
                        Thread({
                            runCatching { input.read() }
                            runCatching { upstream.close() }
                        }, "codex-link-events-retire").start()
                    }
                    if (method != "HEAD") copy(upstreamInput, output, responseLength, flush = path == "/api/events")
                    output.flush()
                } finally {
                    sockets.remove(upstream)
                }
            }
        } catch (_: Exception) {
            if (!started) {
                if (method == "POST") error(output, 503, "delivery_uncertain", "投递状态未确认，请先核对操作结果")
                else error(output, 503, "workspace_offline", "这台主机的连接暂时中断", method == "HEAD")
            }
        }
    }

    private fun reply(output: OutputStream, code: Int, body: ByteArray, type: String = "application/json; charset=utf-8",
                      head: Boolean = false, extra: List<Pair<String, String>> = emptyList()) {
        writeHead(output, "HTTP/1.1 $code Response", responseHeaders() +
            listOf("Content-Type" to type, "Content-Length" to body.size.toString()) + extra)
        if (!head) output.write(body)
        output.flush()
    }

    private fun error(output: OutputStream, code: Int, reason: String, message: String, head: Boolean = false) =
        reply(output, code, """{"error":${json(reason)},"message":${json(message)}}""".bytes(), head = head)

    override fun close() = synchronized(gate) {
        retiring = true
        proof = null
        cookie = null
        if (leases == 0) shutdown()
    }

    private fun shutdown() {
        runCatching { listener.close() }
        sockets.forEach { runCatching { it.close() } }
    }

    private fun responseHeaders(htmlFrame: Boolean = false): List<Pair<String, String>> {
        val policy = if (htmlFrame) htmlFramePolicy else
            "$workspacePolicy; frame-src " + HTML_FRAME_PATHS.joinToString(" ") { origin + it }
        return commonResponseHeaders + listOf(
            "X-Frame-Options" to if (htmlFrame) "SAMEORIGIN" else "DENY",
            "Content-Security-Policy" to policy
        ) + if (htmlFrame) listOf("X-DNS-Prefetch-Control" to "off") else emptyList()
    }
}

private val readPaths = setOf("/api/session", "/api/status", "/api/projects", "/api/threads", "/api/thread-search",
    "/api/usage", "/api/events", "/api/files", "/api/file-text", "/api/media", "/api/pdf", "/api/pdf/page") + HTML_FRAME_PATHS
private val writePaths = setOf("/api/action", "/api/upload", "/api/upload-file")
private val itemPath = Regex("/api/view/[a-fA-F0-9-]{36}(/detail)?|/api/action/[A-Za-z0-9_-]{16,80}")
private val statusLine = Regex("HTTP/1\\.[01] ([1-5][0-9][0-9])(?: .*)?")
private val mediaPaths = setOf("/api/media", "/api/pdf/page")
private val mediaTypes = setOf("image/jpeg", "image/png", "image/gif", "image/webp", "application/pdf", "application/octet-stream")
private val requestFields = listOf("Range", "If-Range", "Last-Event-ID", "X-CSRF-Token", "Content-Type", "X-File-Name")
private val responseFields = setOf("content-type", "content-length", "content-encoding", "content-disposition",
    "content-range", "accept-ranges", "etag", "x-content-sha256", "x-content-sha256-pending", "x-codex-link-preview")
private const val MAX_HTML_RESPONSE = 16L * 1024 * 1024
private val commonResponseHeaders = listOf(
    "Connection" to "close", "Cache-Control" to "no-store", "X-Content-Type-Options" to "nosniff",
    "Cross-Origin-Resource-Policy" to "same-origin", "Referrer-Policy" to "no-referrer",
    "Permissions-Policy" to "camera=(), microphone=(), geolocation=()"
)
private const val workspacePolicy = "default-src 'self'; script-src 'self'; style-src 'self'; " +
    "img-src 'self' data: blob:; connect-src 'self'; font-src 'self'; object-src 'none'; " +
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
private const val htmlFramePolicy = "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' data:; " +
    "style-src 'unsafe-inline' data:; img-src data: blob:; font-src data:; media-src data: blob:; " +
    "connect-src 'none'; worker-src 'none'; frame-src 'none'; object-src 'none'; " +
    "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"

internal const val FLOW_ENGINE = "vendor/mermaid-flow-1.1.3/flowchart.min.js"

internal fun assetType(name: String): String? = when (name) {
    "index.html" -> "text/html; charset=utf-8"
    "app.css", "workspace.css", "vendor/katex-0.19.1/katex.min.css" -> "text/css; charset=utf-8"
    "app.js", "workspace.js", "math.js", "flowchart.js", "flowchart-worker.js",
    "vendor/katex-0.19.1/katex.min.js", FLOW_ENGINE -> "text/javascript; charset=utf-8"
    "icon.svg" -> "image/svg+xml"
    else -> if (Regex("vendor/katex-0\\.19\\.1/fonts/KaTeX_[A-Za-z-]+\\.woff2").matches(name)) "font/woff2" else null
}

private data class Head(val start: String, val headers: Map<String, List<String>>) {
    fun values(name: String) = headers[name.lowercase(Locale.ROOT)].orEmpty()
    fun value(name: String) = values(name).singleOrNull()
    fun length(max: Int) = value("content-length")?.takeIf { it.matches(Regex("[0-9]{1,9}")) }
        ?.toIntOrNull()?.takeIf { it <= max }
}

private fun readHead(input: InputStream): Head {
    var budget = 32_768
    fun line(): String {
        val value = StringBuilder()
        while (budget-- > 0) {
            val byte = input.read()
            if (byte < 0) throw EOFException()
            if (byte == 13) {
                require(budget-- > 0 && input.read() == 10)
                return value.toString()
            }
            require(byte >= 32 && byte != 127 || byte == 9)
            value.append(byte.toChar())
        }
        throw IllegalArgumentException("Header is too large")
    }
    val start = line()
    val headers = linkedMapOf<String, MutableList<String>>()
    while (true) {
        val line = line()
        if (line.isEmpty()) return Head(start, headers)
        val name = line.substringBefore(':')
        require(name.length < line.length && name.matches(Regex("[A-Za-z0-9!-]+")))
        headers.getOrPut(name.lowercase(Locale.ROOT)) { arrayListOf() }.add(line.substring(name.length + 1).trim())
    }
}

private fun writeHead(output: OutputStream, start: String, fields: List<Pair<String, String>>) {
    val message = buildString {
        append(start).append("\r\n")
        for ((key, value) in fields) append(key).append(": ").append(value).append("\r\n")
        append("\r\n")
    }
    output.write(message.toByteArray(ascii))
}

private fun InputStream.readExactly(length: Int): ByteArray {
    val bytes = ByteArray(length)
    var offset = 0
    while (offset < length) {
        val count = read(bytes, offset, length - offset)
        if (count < 0) throw EOFException()
        offset += count
    }
    return bytes
}

private fun copy(input: InputStream, output: OutputStream, length: Long?, flush: Boolean = false) {
    val buffer = ByteArray(65_536)
    var remaining = length
    while (remaining == null || remaining > 0) {
        val size = if (remaining == null) buffer.size else minOf(remaining, buffer.size.toLong()).toInt()
        val read = input.read(buffer, 0, size)
        if (read < 0) {
            if (remaining != null) throw EOFException()
            return
        }
        output.write(buffer, 0, read)
        if (flush) output.flush()
        remaining = remaining?.minus(read)
    }
}

private fun fields(query: String?): List<Triple<String, String, String>> {
    if (query.isNullOrEmpty()) return emptyList()
    val pairs = query.split('&', limit = 41)
    require(pairs.size <= 40)
    return pairs.map { field ->
        Triple(URLDecoder.decode(field.substringBefore('='), "UTF-8"),
            URLDecoder.decode(field.substringAfter('=', ""), "UTF-8"), field)
    }
}

private fun equal(left: String?, right: String?): Boolean =
    left != null && right != null && keyPattern.matches(left) &&
        MessageDigest.isEqual(left.bytes(), right.bytes())

private fun String.bytes() = toByteArray(Charsets.UTF_8)

private fun json(value: String?): String {
    if (value == null) return "null"
    return buildString {
        append('"')
        for (char in value) when (char) {
            '"' -> append("\\\"")
            '\\' -> append("\\\\")
            in '\u0000'..'\u001f' -> append("\\u").append(char.code.toString(16).padStart(4, '0'))
            else -> append(char)
        }
        append('"')
    }
}
