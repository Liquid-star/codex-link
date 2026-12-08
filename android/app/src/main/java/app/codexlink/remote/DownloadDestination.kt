package app.codexlink.remote

import android.content.ContentResolver
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.ParcelFileDescriptor
import android.provider.DocumentsContract
import android.system.Os
import android.system.OsConstants
import android.util.AtomicFile
import org.json.JSONObject
import java.io.Closeable
import java.io.File
import java.io.FileNotFoundException
import java.security.MessageDigest

internal data class DownloadPlan(val source: DownloadSource, val name: String, val mime: String, val file: DownloadFile) {
    val suggestedName get() = if (file.resumable) "$name.part" else name

    fun toJson() = JSONObject()
        .put("profile", source.profile).put("host", source.host).put("target", source.target)
        .put("name", name).put("mime", mime).put("length", file.length)
        .put("etag", file.etag ?: JSONObject.NULL).put("resumable", file.resumable)

    companion object {
        fun fromJson(value: JSONObject): DownloadPlan {
            val source = DownloadSource(value.getString("profile"), value.getString("host"), value.getString("target"))
            val file = DownloadFile(value.getLong("length"), value.optString("etag").takeUnless { value.isNull("etag") },
                value.getBoolean("resumable"))
            val name = value.getString("name")
            val mime = value.getString("mime")
            require(name.length in 1..120 && name.none { it.isISOControl() || it == '/' || it == '\\' })
            require(mime == "application/pdf" || mime == "application/octet-stream")
            return DownloadPlan(source, name, mime, file)
        }
    }
}

internal data class SavedDownload(
    val id: String, val plan: DownloadPlan, val uri: Uri, val partName: String, val offset: Long = 0,
) {
    init {
        require(id.matches(Regex("[0-9a-f-]{36}")) && uri.scheme == "content")
        require(plan.file.resumable && offset in 0..plan.file.length)
        require(isPartialName(partName) && partName.length <= 255 &&
            partName.none { it.isISOControl() || it == '/' || it == '\\' })
    }
}

private fun isPartialName(value: String) =
    value.removeSuffix(".bin").endsWith(".part") && value.removeSuffix(".bin").length > 5

internal class ResumeFileStore(context: Context) {
    private val atomic = AtomicFile(File(context.noBackupFilesDir, "resumable-download.json"))

    fun read(): SavedDownload? {
        val bytes = try { atomic.readFully() } catch (_: FileNotFoundException) { return null }
        val value = JSONObject(bytes.toString(Charsets.UTF_8))
        return SavedDownload(value.getString("id"), DownloadPlan.fromJson(value.getJSONObject("plan")),
            Uri.parse(value.getString("uri")), value.getString("partName"), value.getLong("offset"))
    }

    fun save(value: SavedDownload) {
        val encoded = JSONObject().put("id", value.id).put("plan", value.plan.toJson())
            .put("uri", value.uri.toString()).put("partName", value.partName).put("offset", value.offset)
        val output = atomic.startWrite()
        try {
            output.write(encoded.toString().toByteArray(Charsets.UTF_8))
            atomic.finishWrite(output)
        } catch (failure: Exception) {
            atomic.failWrite(output)
            throw failure
        }
    }

    fun clear() = atomic.delete()
}

internal const val DOWNLOAD_GRANTS = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION
internal class DownloadStorageIssue(message: String) : RuntimeException(message)

internal object DownloadDestination {
    fun takePermission(context: Context, uri: Uri, flags: Int): String {
        if (uri.scheme != "content" || !DocumentsContract.isDocumentUri(context, uri) ||
            flags and DOWNLOAD_GRANTS != DOWNLOAD_GRANTS)
            throw DownloadStorageIssue("请在支持续传的手机内部存储中选择保存位置")
        val resolver = context.contentResolver
        val (name, info) = document(resolver, uri)
        if (!isPartialName(name) || info and DocumentsContract.Document.FLAG_SUPPORTS_RENAME == 0 ||
            info and DocumentsContract.Document.FLAG_SUPPORTS_WRITE == 0)
            throw DownloadStorageIssue("此位置需要支持写入和重命名，文件名请保留 .part")
        try {
            resolver.takePersistableUriPermission(uri, DOWNLOAD_GRANTS)
        } catch (_: SecurityException) {
            throw DownloadStorageIssue("此位置无法保留续传权限，请选择手机内部存储")
        }
        return name
    }

    fun open(context: Context, job: SavedDownload): DownloadTarget {
        val resolver = context.contentResolver
        if (document(resolver, job.uri).first != job.partName)
            throw DownloadIssue("部分下载文件已改名，请重新选择位置")
        val handle = resolver.openFileDescriptor(job.uri, "rw")
            ?: throw DownloadStorageIssue("无法打开部分下载文件")
        try {
            if (!OsConstants.S_ISREG(Os.fstat(handle.fileDescriptor).st_mode))
                throw DownloadIssue("此保存位置不支持随机写入，请重新选择存储位置")
            return DownloadTarget(handle)
        } catch (error: Exception) {
            handle.close()
            throw error
        }
    }

    fun finish(context: Context, job: SavedDownload): Uri {
        val resolver = context.contentResolver
        if (document(resolver, job.uri).first != job.partName)
            throw DownloadIssue("部分下载文件已改名，请在文件管理器检查")
        val name = job.partName.removeSuffix(".bin").removeSuffix(".part")
        return DocumentsContract.renameDocument(resolver, job.uri, name)
            ?: throw DownloadStorageIssue("文件已校验，暂时无法重命名，请重试保存")
    }

    fun deletePart(context: Context, job: SavedDownload): Boolean {
        val resolver = context.contentResolver
        return runCatching {
            document(resolver, job.uri).first == job.partName && DocumentsContract.deleteDocument(resolver, job.uri)
        }.getOrDefault(false)
    }

    fun release(context: Context, uri: Uri) {
        runCatching { context.contentResolver.releasePersistableUriPermission(uri, DOWNLOAD_GRANTS) }
    }

    private fun document(resolver: ContentResolver, uri: Uri): Pair<String, Int> {
        val name = DocumentsContract.Document.COLUMN_DISPLAY_NAME
        val flags = DocumentsContract.Document.COLUMN_FLAGS
        val result = resolver.query(uri, arrayOf(name, flags), null, null, null)?.use {
            if (it.moveToFirst() && !it.isNull(0)) it.getString(0) to it.getInt(1) else null
        }
        return result ?: throw DownloadStorageIssue("保存位置无法访问，请检查文件和可用空间")
    }
}

internal class DownloadTarget(private val handle: ParcelFileDescriptor) : Closeable {
    private val fd = handle.fileDescriptor
    fun size(): Long = Os.fstat(fd).st_size
    fun truncate(size: Long) = Os.ftruncate(fd, size)
    fun sync() = Os.fsync(fd)

    fun write(offset: Long, buffer: ByteArray, count: Int) {
        var position = 0
        while (position < count) {
            val written = Os.pwrite(fd, buffer, position, count - position, offset + position)
            if (written <= 0) throw DownloadStorageIssue("写入中断，请检查目标存储空间")
            position += written
        }
    }

    fun checksum(length: Long): String {
        val digest = MessageDigest.getInstance("SHA-256")
        val buffer = ByteArray(64 * 1024)
        var offset = 0L
        while (offset < length) {
            val count = Os.pread(fd, buffer, 0, minOf(buffer.size.toLong(), length - offset).toInt(), offset)
            if (count <= 0) throw DownloadIssue("部分下载文件已变化，请重新开始下载")
            digest.update(buffer, 0, count)
            offset += count
        }
        if (size() != length) throw DownloadIssue("部分下载文件已变化，请重新开始下载")
        return digest.digest().joinToString("") { "%02x".format(it.toInt() and 0xff) }
    }

    override fun close() = handle.close()
}
