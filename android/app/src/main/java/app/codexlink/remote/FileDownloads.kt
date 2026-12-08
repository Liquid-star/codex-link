package app.codexlink.remote

import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import java.io.File
import java.util.UUID
import java.util.concurrent.CopyOnWriteArraySet
import java.util.concurrent.atomic.AtomicBoolean

data class DownloadState(val id: String = "", val stage: String = "idle", val message: String = "",
    val uri: Uri? = null, val mime: String? = null)

/** One download at a time. Large jobs and their committed offsets survive process recreation. */
object FileDownloads {
    private const val CHECKPOINT_BYTES = 8L * 1024 * 1024
    private val main = Handler(Looper.getMainLooper())
    private val busy = AtomicBoolean(false)
    private val listeners = CopyOnWriteArraySet<(DownloadState) -> Unit>()
    @Volatile private var saved: SavedDownload? = null
    @Volatile private var state = DownloadState()
    val running get() = busy.get()

    fun observe(listener: (DownloadState) -> Unit) {
        listeners.add(listener)
        listener(state)
    }

    fun remove(listener: (DownloadState) -> Unit) { listeners.remove(listener) }

    private fun publish(value: DownloadState) {
        state = value
        main.post { if (state == value) listeners.forEach { it(value) } }
    }

    fun acknowledge(id: String) {
        if (state.id == id && !busy.get()) publish(DownloadState())
    }

    fun restore(context: Context) {
        if (running || saved != null) return
        val job = runCatching { ResumeFileStore(context).read() }.getOrNull() ?: return
        saved = job
        publish(paused(job, "连接原电脑后继续"))
    }

    internal fun inspect(url: String, callback: (Result<DownloadPlan>) -> Unit): Boolean {
        if (saved != null || !busy.compareAndSet(false, true)) return false
        val id = UUID.randomUUID().toString()
        publish(DownloadState(id, "running", "正在读取文件大小…"))
        Thread({
            val result = runCatching {
                val source = Connection.downloadSource(url) ?: throw DownloadIssue("请连接原电脑后再打开文件")
                val uri = Uri.parse(url)
                val path = uri.getQueryParameter("path") ?: uri.getQueryParameter("upload") ?: "Codex-file"
                val name = path.substringAfterLast('/').substringAfterLast('\\').filterNot(Char::isISOControl)
                    .trim().take(120).ifEmpty { "Codex-file" }
                val mime = if (name.endsWith(".pdf", ignoreCase = true)) "application/pdf" else "application/octet-stream"
                DownloadPlan(source, name, mime, onHost(source) { it.inspect() })
            }
            busy.set(false)
            publish(DownloadState())
            main.post { callback(result) }
        }, "codex-link-download-identity").start()
        return true
    }

    internal fun start(context: Context, plan: DownloadPlan, destination: Uri, flags: Int): Boolean {
        if (saved != null || !busy.compareAndSet(false, true)) return false
        val app = context.applicationContext
        val id = UUID.randomUUID().toString()
        runJob(id) {
            // Reclaim abandoned cache files from older downloads, including pre-0.2.15 large files.
            app.cacheDir.listFiles()?.filter {
                it.isFile && it.name.startsWith("codex-link-download-") && it.name.endsWith(".part")
            }?.forEach { it.delete() }
            if (!plan.file.resumable) {
                saveSmall(app, id, plan, destination)
                return@runJob DownloadState(id, "done", "文件已完整保存", destination, plan.mime)
            }
            val name = DownloadDestination.takePermission(app, destination, flags)
            val job = SavedDownload(id, plan, destination, name)
            try {
                DownloadDestination.open(app, job).use { target ->
                    if (target.size() != 0L) throw DownloadIssue("请选择新建的空文件保存大文件")
                    target.sync()
                }
                remember(ResumeFileStore(app), job)
            } catch (error: Exception) {
                DownloadDestination.release(app, destination)
                throw error
            }
            saveLarge(app, job)
        }
        return true
    }

    fun resume(context: Context): Boolean {
        val job = saved ?: return false
        if (!busy.compareAndSet(false, true)) return false
        val app = context.applicationContext
        runJob(job.id) { saveLarge(app, job) }
        return true
    }

    fun discard(context: Context): Boolean {
        val job = saved ?: return false
        if (!busy.compareAndSet(false, true)) return false
        val app = context.applicationContext
        runJob(job.id) {
            val deleted = DownloadDestination.deletePart(app, job)
            ResumeFileStore(app).clear()
            saved = null
            DownloadDestination.release(app, job.uri)
            DownloadState(job.id, if (deleted) "idle" else "error",
                if (deleted) "" else "下载记录已移除，部分文件可在文件管理器中查看和清理")
        }
        return true
    }

    private fun runJob(id: String, work: () -> DownloadState) {
        publish(DownloadState(id, "running", "正在准备文件…"))
        Thread({
            val result = try {
                work()
            } catch (error: Exception) {
                val job = saved
                val message = when (error) {
                    is DownloadIssue, is DownloadStorageIssue -> error.message.orEmpty()
                    else -> "请检查目标位置和可用存储空间"
                }
                if (job == null) DownloadState(id, "error", message)
                else paused(job, message, blocked = error is DownloadIssue && !error.retryable)
            }
            busy.set(false)
            publish(result)
        }, "codex-link-download").start()
    }

    private fun saveSmall(app: Context, id: String, plan: DownloadPlan, destination: Uri) {
        val temporary = File.createTempFile("codex-link-download-", ".part", app.cacheDir)
        try {
            if (plan.file.length > app.cacheDir.usableSpace)
                throw DownloadStorageIssue("手机的临时存储空间不足")
            publish(DownloadState(id, "running", "正在下载原文件…"))
            onHost(plan.source) { http ->
                temporary.outputStream().use { http.copySmall(plan.file, it) }
            }
            publish(DownloadState(id, "running", "已校验完成，正在保存文件…"))
            val output = app.contentResolver.openOutputStream(destination, "wt")
                ?: throw DownloadStorageIssue("无法写入所选文件")
            output.use { stream -> temporary.inputStream().use { it.copyTo(stream, 64 * 1024) } }
        } finally {
            temporary.delete()
        }
    }

    private fun saveLarge(app: Context, initial: SavedDownload): DownloadState {
        val store = ResumeFileStore(app)
        val delays = listOf(2000L, 5000L, 10000L, 20000L)
        var failures = 0
        while (true) {
            val job = checkNotNull(saved)
            check(job.id == initial.id)
            try {
                if (job.offset < job.plan.file.length) receive(app, store, job)
                val complete = checkNotNull(saved)
                publish(DownloadState(job.id, "running", "已收齐，正在核对 SHA-256…"))
                val expected = awaitChecksum(complete)
                DownloadDestination.open(app, complete).use { target ->
                    if (!target.checksum(complete.plan.file.length).equals(expected, ignoreCase = true))
                        throw DownloadIssue("文件 SHA-256 不符，请重新开始下载")
                }
                val uri = DownloadDestination.finish(app, complete)
                store.clear()
                saved = null
                DownloadDestination.release(app, complete.uri)
                if (uri != complete.uri) DownloadDestination.release(app, uri)
                val openable = uri.takeIf {
                    app.checkUriPermission(it, android.os.Process.myPid(), android.os.Process.myUid(),
                        Intent.FLAG_GRANT_READ_URI_PERMISSION) == PackageManager.PERMISSION_GRANTED
                }
                return DownloadState(job.id, "done", "文件已完整校验并保存", openable, job.plan.mime)
            } catch (error: DownloadIssue) {
                if (!error.retryable) throw error
                val latest = checkNotNull(saved)
                if (latest.offset - job.offset >= CHECKPOINT_BYTES) failures = 0
                if (failures == delays.size) throw error
                publish(DownloadState(job.id, "running", "正在等待原电脑续传 · " + progress(latest)))
                Thread.sleep(delays[failures++])
            }
        }
    }

    private fun receive(app: Context, store: ResumeFileStore, job: SavedDownload) {
        onHost(job.plan.source) { http ->
            http.inspect(job.plan.file)
            DownloadDestination.open(app, job).use { target ->
                val length = target.size()
                if (length < job.offset || length - job.offset > CHECKPOINT_BYTES + 64 * 1024 || length > job.plan.file.length)
                    throw DownloadIssue("部分下载文件已变化，请重新开始下载")
                if (length != job.offset) target.truncate(job.offset)
                var position = job.offset
                var committed = job.offset
                var nextUpdate = 0L
                fun checkpoint() {
                    if (position == committed) return
                    target.sync()
                    remember(store, job.copy(offset = position))
                    committed = position
                }
                try {
                    http.copyRange(job.plan.file, position) { buffer, count ->
                        try {
                            target.write(position, buffer, count)
                            position += count
                            if (position - committed >= CHECKPOINT_BYTES) checkpoint()
                        } catch (_: Exception) {
                            throw DownloadStorageIssue("保存空间或写入权限不足，检查后可继续下载")
                        }
                        val now = SystemClock.elapsedRealtime()
                        if (now >= nextUpdate) {
                            nextUpdate = now + 500L
                            publish(DownloadState(job.id, "running", "正在写入所选位置 · " + progress(job.copy(offset = position))))
                        }
                    }
                } finally {
                    checkpoint()
                }
            }
        }
    }

    private fun awaitChecksum(job: SavedDownload): String {
        val deadline = SystemClock.elapsedRealtime() + 3 * 60_000L
        while (SystemClock.elapsedRealtime() < deadline) {
            onHost(job.plan.source) { it.checksum(job.plan.file) }?.let { return it }
            Thread.sleep(2000)
        }
        throw DownloadIssue("原文件仍在校验，稍后可继续确认", retryable = true)
    }

    private fun remember(store: ResumeFileStore, job: SavedDownload) {
        store.save(job)
        saved = job
    }

    private fun <T> onHost(source: DownloadSource, use: (DownloadHttp) -> T): T {
        val route = Connection.downloadRoute(source)
            ?: throw DownloadIssue("原电脑暂时离线，连接后可继续", retryable = true)
        return route.use {
            use(DownloadHttp(route.port, source.target, route.cookie) { Connection.expireDownloadRoute(source, route.cookie) })
        }
    }

    private fun progress(job: SavedDownload) = "${job.offset * 100 / job.plan.file.length}%"
    private fun paused(job: SavedDownload, message: String, blocked: Boolean = false) =
        DownloadState(job.id, if (blocked) "blocked" else "paused", "${progress(job)} · $message")
}
