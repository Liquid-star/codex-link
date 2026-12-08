package app.codexlink.remote

import javax.crypto.AEADBadTagException
import org.junit.Assert.*
import org.junit.Test

class ProfileBackupTest {
    private val password = "备份测试-Portable42".toCharArray()
    private val sample = """{"profiles":[{"label":"验证主机","privateKey":"synthetic-ssh-key"}],"hostPins":{}}"""
        .toByteArray(Charsets.UTF_8)

    @Test fun archivesRoundTripAndUseFreshRandomness() {
        val first = ProfileBackup.seal(sample, password)
        val second = ProfileBackup.seal(sample, password)
        assertFalse(first.contentEquals(second))
        assertFalse(String(first, Charsets.UTF_8).contains("synthetic-ssh-key"))
        assertArrayEquals(sample, ProfileBackup.open(first, password))
    }

    @Test fun aWrongPasswordOrChangedCiphertextCannotOpen() {
        val archive = ProfileBackup.seal(sample, password)
        assertThrows(AEADBadTagException::class.java) { ProfileBackup.open(archive, "wrong-password".toCharArray()) }
        archive[archive.lastIndex] = (archive.last().toInt() xor 1).toByte()
        assertThrows(AEADBadTagException::class.java) { ProfileBackup.open(archive, password) }
    }

    @Test fun rejectsUnsupportedAndOversizeFiles() {
        val archive = ProfileBackup.seal(sample, password)
        assertThrows(IllegalArgumentException::class.java) {
            ProfileBackup.open(archive.copyOf(10), password)
        }
        assertThrows(IllegalArgumentException::class.java) {
            ProfileBackup.open(ByteArray(ProfileBackup.MAX_FILE_BYTES + 1), password)
        }
        archive[0] = 0
        assertThrows(IllegalArgumentException::class.java) { ProfileBackup.open(archive, password) }
    }
}
