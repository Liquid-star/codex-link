package app.codexlink.remote

import org.junit.Assert.assertEquals
import org.junit.Test

class ProfileBackupMergeTest {
    @Test fun matchesIndependentProfilesForTheSameHostWithoutDroppingOtherHosts() {
        val localWindows = Profile(id = "local-windows", label = "旧 Windows", expectedHost = "b".repeat(20))
        val separate = Profile(id = "local-other", label = "本机另存")
        val backedUp = localWindows.copy(id = "other-app-windows", label = "Windows")
        val updatedOffice = Profile(label = "办公室")

        val merged = mergeImportedProfiles(listOf(Profile(), localWindows, separate), listOf(updatedOffice, backedUp))

        assertEquals(listOf(updatedOffice, backedUp.copy(id = localWindows.id), separate), merged)
    }

    @Test fun givesExactIdsPriorityWhenTheBackupContainsMultipleProfilesForOneIdentity() {
        val local = Profile(id = "windows", label = "旧配置", expectedHost = "b".repeat(20))
        val replacement = local.copy(label = "已更新")
        val second = local.copy(id = "alternate", label = "另一条记录")

        val merged = mergeImportedProfiles(listOf(Profile(), local), listOf(Profile(), second, replacement))

        assertEquals(listOf(Profile(), replacement, second), merged)
    }
}
