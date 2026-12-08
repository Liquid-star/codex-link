package app.codexlink.remote

import java.security.MessageDigest

/** Never interpret early EOF as a successful saved artifact. */
class DownloadIntegrity(private val expectedLength:Long,private val expectedSha256:String?){
    companion object{const val MAX_BYTES=5L*1024*1024*1024}
    private val hash=MessageDigest.getInstance("SHA-256")
    var received=0L
        private set
    init{
        require(expectedLength in -1..MAX_BYTES){"文件大小超出限制"}
        require(expectedSha256==null||expectedSha256.matches(Regex("[a-fA-F0-9]{64}"))){"文件校验信息无效"}
        require(expectedLength>=0||expectedSha256!=null){"服务器未提供文件完整性信息"}
    }
    fun update(bytes:ByteArray,count:Int){
        require(count in 0..bytes.size)
        received+=count
        check(received<=MAX_BYTES&&(expectedLength<0||received<=expectedLength)){"接收的文件大小不符"}
        hash.update(bytes,0,count)
    }
    fun finish(checksum:String?=expectedSha256){
        check(expectedLength<0||received==expectedLength){"文件未完整接收"}
        val actual=hash.digest().joinToString(""){(it.toInt() and 255).toString(16).padStart(2,'0')}
        check(checksum==null||actual.equals(checksum,ignoreCase=true)){"文件内容校验未通过"}
    }
}
