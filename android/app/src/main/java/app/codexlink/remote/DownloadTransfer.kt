package app.codexlink.remote

import java.io.IOException
import java.io.OutputStream
import java.net.HttpURLConnection
import java.net.Proxy
import java.net.URI
import java.net.URL

internal const val RESUMABLE_FILE_BYTES = 128L * 1024 * 1024
internal val fileETag = Regex("\"[a-f0-9]{32}\"")
internal val fileSha256 = Regex("[a-fA-F0-9]{64}")

internal data class DownloadSource(val profile: String, val host: String, val target: String) {
    init {
        require(profile.matches(Regex("[a-z][a-z0-9_-]{0,39}")))
        require(host.matches(Regex("[a-f0-9]{20,64}")))
        val uri = URI(target)
        require(target.length <= 8192 && !uri.isAbsolute && uri.rawAuthority == null &&
            uri.rawPath == "/api/media" && uri.rawQuery != null && uri.rawFragment == null)
    }
}

internal data class DownloadFile(val length: Long, val etag: String?, val resumable: Boolean) {
    init {
        require(length in 0..DownloadIntegrity.MAX_BYTES)
        require(!resumable || length > RESUMABLE_FILE_BYTES && etag?.let(fileETag::matches) == true)
    }
}

internal class DownloadIssue(message: String, val retryable: Boolean = false) : RuntimeException(message)

internal class DownloadHttp(
    port: Int, private val target: String, private val sessionKey: String, private val reauthenticate: () -> Unit,
) {
    private val origin = "http://127.0.0.1:$port"
    private val resumeTarget = "$target&resume=1"

    fun inspect(file: DownloadFile? = null): DownloadFile =
        request("HEAD", resumeTarget, etag = file?.etag) { response ->
            expect(response, 200)
            val length = response.getHeaderField("Content-Length")?.toLongOrNull()
                ?: throw DownloadIssue("电脑没有提供有效的文件大小")
            if (length !in 0..DownloadIntegrity.MAX_BYTES) throw DownloadIssue("文件大于聊天下载上限")
            val etag = response.getHeaderField("ETag")
            val resumable = response.getHeaderField("X-Codex-Link-Resumable") == "1"
            if (length > RESUMABLE_FILE_BYTES && (!resumable || etag?.let(fileETag::matches) != true))
                throw DownloadIssue("请将这台电脑的网关升级到支持大文件续传的版本")
            val actual = DownloadFile(length, etag, resumable)
            if (file != null && actual != file) throw changedFile()
            actual
        }

    fun copySmall(file: DownloadFile, output: OutputStream) {
        require(file.length <= RESUMABLE_FILE_BYTES)
        request("GET", target) { response ->
            expect(response, 200)
            if (response.getHeaderField("Content-Length")?.toLongOrNull() != file.length ||
                file.etag != null && response.getHeaderField("ETag") != file.etag) throw changedFile()
            val integrity = DownloadIntegrity(file.length, response.getHeaderField("X-Content-SHA256"))
            readBody(response, file.length) { buffer, count ->
                integrity.update(buffer, count)
                output.write(buffer, 0, count)
            }
            integrity.finish()
        }
    }

    fun copyRange(file: DownloadFile, offset: Long, write: (ByteArray, Int) -> Unit) {
        require(file.resumable && offset in 0 until file.length)
        request("GET", resumeTarget, etag = file.etag, range = "bytes=$offset-") { response ->
            expect(response, 206)
            val length = file.length - offset
            if (response.getHeaderField("ETag") != file.etag ||
                response.getHeaderField("Content-Range") != "bytes $offset-${file.length - 1}/${file.length}" ||
                response.getHeaderField("Content-Length")?.toLongOrNull() != length)
                throw DownloadIssue("电脑返回的续传范围与原文件不符")
            readBody(response, length, write)
        }
    }

    fun checksum(file: DownloadFile): String? {
        require(file.resumable)
        return request("HEAD", "$resumeTarget&checksum=1", etag = file.etag) { response ->
            val status = response.responseCode
            if (status != 202) expect(response, 200)
            if (response.getHeaderField("ETag") != file.etag) throw changedFile()
            if (status == 202) null
            else response.getHeaderField("X-Content-SHA256")?.takeIf(fileSha256::matches)
                ?: throw DownloadIssue("电脑没有提供有效的 SHA-256 校验值")
        }
    }

    private fun readBody(response: HttpURLConnection, length: Long, write: (ByteArray, Int) -> Unit) {
        if (response.getHeaderField("Content-Encoding") !in setOf(null, "identity"))
            throw DownloadIssue("电脑返回的文件编码与原件不符")
        val buffer = ByteArray(64 * 1024)
        response.inputStream.use { input ->
            var remaining = length
            while (remaining > 0) {
                val count = input.read(buffer, 0, minOf(remaining, buffer.size.toLong()).toInt())
                if (count < 0) throw DownloadIssue("文件传输中断", retryable = true)
                if (count == 0) continue
                write(buffer, count)
                remaining -= count
            }
        }
    }

    private fun changedFile() = DownloadIssue("电脑上的原文件已变化，请重新开始下载")

    private fun expect(response: HttpURLConnection, expected: Int) {
        val status = response.responseCode
        if (status == expected) return
        when (status) {
            401 -> {
                reauthenticate()
                throw DownloadIssue("正在重新认证电脑连接", retryable = true)
            }
            404, 412, 416 -> throw changedFile()
            413 -> throw DownloadIssue("文件超过这台电脑网关的下载上限")
            408, 429, 500, 502, 503, 504 -> throw DownloadIssue("暂时无法读取电脑上的文件", retryable = true)
            else -> throw DownloadIssue("电脑返回的下载响应无效")
        }
    }

    private fun <T> request(
        method: String, path: String, etag: String? = null, range: String? = null,
        read: (HttpURLConnection) -> T,
    ): T {
        val connection = URL(origin + path).openConnection(Proxy.NO_PROXY) as HttpURLConnection
        try {
            connection.requestMethod = method
            connection.instanceFollowRedirects = false
            connection.connectTimeout = 10_000
            connection.readTimeout = 30_000
            connection.useCaches = false
            connection.setRequestProperty("Cookie", "$SESSION_COOKIE=$sessionKey")
            connection.setRequestProperty("Accept-Encoding", "identity")
            connection.setRequestProperty("Connection", "close")
            if (etag != null) connection.setRequestProperty("If-Match", etag)
            if (range != null) connection.setRequestProperty("Range", range)
            return read(connection)
        } catch (_: IOException) {
            throw DownloadIssue("电脑连接中断", retryable = true)
        } finally {
            connection.disconnect()
        }
    }
}
