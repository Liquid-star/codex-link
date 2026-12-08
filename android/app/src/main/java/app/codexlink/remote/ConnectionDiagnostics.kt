package app.codexlink.remote

import java.net.ConnectException
import java.net.NoRouteToHostException
import java.net.SocketTimeoutException
import java.net.UnknownHostException

data class ConnectionProblem(val message:String,val permanent:Boolean)

/** Classify locally; never display arbitrary exception text containing key/API data. */
object ConnectionDiagnostics{
    fun describe(operation:String,error:Throwable):ConnectionProblem{
        val causes=generateSequence(error){it.cause}.take(8).toList()
        val hint=causes.joinToString(" "){it.message.orEmpty()}.lowercase(java.util.Locale.ROOT)
        val (reason,permanent)=when{
            listOf("auth fail","auth cancel","userauth fail").any{hint.contains(it)}->"SSH 认证未通过，请确认这一跳的用户名及密钥登记" to true
            hint.contains("hostkey")||hint.contains("host key")->"服务器指纹未通过校验，请核对主机身份" to true
            hint.contains("algorithm negotiation")||causes.any{it is java.security.NoSuchAlgorithmException}->"SSH 加密算法不可用，请把此提示反馈给维护者" to true
            hint.contains("privatekey")||hint.contains("private key")->"私钥未能解锁，请检查私钥文件及解锁口令" to true
            causes.any{it is SocketTimeoutException}||hint.contains("timed out")||hint.contains("timeout")->"连接超时，请检查网络及对应 SSH 入口" to false
            causes.any{it is ConnectException}||hint.contains("connection refused")->"连接被拒绝，请检查端口和反向 SSH 是否在线" to false
            causes.any{it is NoRouteToHostException}->"网络无法到达目标地址" to false
            causes.any{it is UnknownHostException}->"服务器地址无法解析" to false
            hint.contains("connection reset")->"连接被对端重置" to false
            hint.contains("session is down")||hint.contains("ssh 连接已中断")->"SSH 会话已断开" to false
            else->"连接未完成（诊断码 ${causes.last().javaClass.simpleName}）" to false
        }
        return ConnectionProblem("$operation：$reason",permanent)
    }
}

object SshKeyInput{
    fun normalize(value:String):String{
        val text=value.removePrefix("\uFEFF").replace("\r\n","\n").replace('\r','\n').trim()
        require(text.length<=65536){"私钥文件过大，请选择单个 .key 或 .pem 文件"}
        val header=Regex("^-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----").find(text)
        require(header!=null&&text.endsWith("-----END ${header.groupValues[1]}-----")){
            "请导入解压后的 .key 私钥全文；不能填口令、.pub 公钥或 ZIP。口令填下一框。"
        }
        return text+"\n"
    }
}
