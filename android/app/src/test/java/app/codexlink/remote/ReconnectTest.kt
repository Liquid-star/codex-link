package app.codexlink.remote

import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread
import org.junit.Assert.*
import org.junit.Test

class ReconnectTest {
    @Test fun countdownUsesTheScheduledDeadlineAndClearsOnConnect() {
        val refused = ConnectionState(stage = "retry", message = "SSH 连接被拒绝", retryAtMs = 100_000)
        assertEquals("SSH 连接被拒绝 · 30 秒后重连", refused.displayMessage(70_000))
        assertEquals("SSH 连接被拒绝 · 29 秒后重连", refused.displayMessage(71_000))
        assertEquals("SSH 连接被拒绝 · 1 秒后重连", refused.displayMessage(99_999))
        assertEquals("SSH 连接被拒绝 · 正在重连", refused.displayMessage(100_001))
        assertEquals("SSH 连接被拒绝 · 正在准备重连", refused.copy(retryAtMs = null).displayMessage(80_000))
        assertNull(refused.copy(stage = "connected").retryRemaining(80_000))
    }

    @Test fun deadlineAllowsForTimeSpentInBackgroundAndCapsBackoff() {
        assertEquals(listOf(2_000L, 4_000L, 8_000L, 16_000L, 30_000L, 30_000L),
            (1..6).map(::retryDelayMillis))
        var now = 10_000L
        val waits = mutableListOf<Long>()
        awaitRetryDeadline(40_000, active = { true }, clock = { now }) {
            waits.add(it)
            now += 29_850L
        }
        assertEquals(listOf(1000L, 150L), waits)
    }

    @Test fun interruptingOneHostsWaitLeavesTheOtherWaitInProgress() {
        val waiting = CountDownLatch(2)
        val release = CountDownLatch(1)
        val requested = CountDownLatch(1)
        fun host(onInterrupted: () -> Unit) = thread(isDaemon = true) {
            try {
                awaitRetryDeadline(Long.MAX_VALUE, active = { true }, clock = { 0L }) {
                    waiting.countDown()
                    release.await()
                    throw InterruptedException()
                }
            } catch (_: InterruptedException) {
                onInterrupted()
            }
        }
        val windows = host { requested.countDown() }
        val computer = host {}
        try {
            assertTrue(waiting.await(2, TimeUnit.SECONDS))
            windows.interrupt()
            assertTrue(requested.await(2, TimeUnit.SECONDS))
            windows.join(2000)
            assertFalse(windows.isAlive)
            assertTrue(computer.isAlive)
        } finally {
            release.countDown()
            windows.join(2000)
            computer.join(2000)
        }
    }

    @Test fun retryIsAvailableOnlyForFailedHostsWithTheAppliedConfiguration() {
        for (stage in listOf("retry", "error")) assertTrue(ConnectionState(stage = stage).canReconnect)
        for (stage in listOf("ready", "connecting", "installing", "starting", "trust", "connected"))
            assertFalse(ConnectionState(stage = stage).canReconnect)

        val saved = Profile(id = "windows", expectedHost = "1".repeat(20), readOnly = true)
        assertTrue(saved.sameAppliedConnection(saved))
        assertFalse(saved.copy(id = "another-host").sameAppliedConnection(saved))
        assertFalse(saved.copy(enabled = false).sameAppliedConnection(saved))
        assertFalse(saved.copy(expectedHost = "2".repeat(20)).sameAppliedConnection(saved))
        assertFalse(saved.copy(readOnly = false).sameAppliedConnection(saved))
        val alternative = saved.route.copy(id = "frp", label = "FRP")
        assertTrue(saved.copy(routes = saved.routes + alternative).sameAppliedConnection(saved))
        assertFalse(saved.copy(routes = saved.routes + alternative, selectedRouteId = alternative.id)
            .sameAppliedConnection(saved))
    }
}
