package app.codexlink.remote

import java.security.MessageDigest
import org.junit.Assert.*
import org.junit.Test

class DownloadIntegrityTest{
    @Test fun earlyEofCannotBeReportedAsSaved(){val check=DownloadIntegrity(36_000_000,null);check.update(ByteArray(8192),8192);assertThrows(IllegalStateException::class.java){check.finish()}}
    @Test fun sameLengthCorruptedContentIsRejected(){val check=DownloadIntegrity(3,"0".repeat(64));check.update("pdf".toByteArray(),3);assertThrows(IllegalStateException::class.java){check.finish()}}
    @Test fun chunkedValidFilePassesBothChecks(){val bytes="verified PDF data".toByteArray();val sha=MessageDigest.getInstance("SHA-256").digest(bytes).joinToString(""){(it.toInt() and 255).toString(16).padStart(2,'0')};val check=DownloadIntegrity(bytes.size.toLong(),sha);check.update(bytes.copyOfRange(0,4),4);check.update(bytes.copyOfRange(4,bytes.size),bytes.size-4);check.finish();assertEquals(bytes.size.toLong(),check.received)}
    @Test fun oversizedOrInvalidChecksumHeaderIsRejectedBeforeTransfer(){assertThrows(IllegalArgumentException::class.java){DownloadIntegrity(DownloadIntegrity.MAX_BYTES+1,null)};assertThrows(IllegalArgumentException::class.java){DownloadIntegrity(1,"not-a-hash")}}
    @Test fun legacyServerWithoutDigestStillRequiresExactLength(){val check=DownloadIntegrity(3,null);check.update("pdf".toByteArray(),3);check.finish();val tooMuch=DownloadIntegrity(2,null);assertThrows(IllegalStateException::class.java){tooMuch.update("pdf".toByteArray(),3)}}
    @Test fun missingLengthAndDigestCannotTreatAnyEofAsSuccess(){assertThrows(IllegalArgumentException::class.java){DownloadIntegrity(-1,null)}}

    @Test fun acceptsFiveGiBInBoundedChunks() {
        val length = 5L * 1024 * 1024 * 1024
        val integrity = DownloadIntegrity(length, null)
        val block = ByteArray(65536)
        repeat((length / block.size).toInt()) { integrity.update(block, block.size) }
        integrity.finish()
        assertEquals(length, integrity.received)
        assertThrows(IllegalArgumentException::class.java) { DownloadIntegrity(length + 1, null) }
    }

    @Test fun checksTheChecksumProvidedAfterTheBody() {
        val bytes = "fixture".toByteArray()
        val valid = DownloadIntegrity(bytes.size.toLong(), null)
        valid.update(bytes, bytes.size)
        val checksum = MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }
        valid.finish(checksum)

        val invalid = DownloadIntegrity(bytes.size.toLong(), null)
        invalid.update(bytes, bytes.size)
        assertThrows(IllegalStateException::class.java) { invalid.finish("0".repeat(64)) }
    }
}
