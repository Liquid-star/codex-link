package app.codexlink.remote

import org.junit.Assert.*
import org.junit.Test
import java.net.SocketTimeoutException

class ConnectionDiagnosticsTest{
    @Test fun authCancelStopsRetriesAndNamesTheFailingHop(){
        val problem=ConnectionDiagnostics.describe("连接 computer 电脑",Exception("Auth cancel"))
        assertTrue(problem.permanent);assertTrue(problem.message.startsWith("连接 computer 电脑"));assertTrue(problem.message.contains("认证"))
    }
    @Test fun nestedTimeoutIsReportedAtTheCorrectOperation(){
        val problem=ConnectionDiagnostics.describe("连接实验跳板",Exception("wrapped",SocketTimeoutException("fixture")))
        assertFalse(problem.permanent);assertTrue(problem.message.contains("实验跳板"));assertTrue(problem.message.contains("超时"))
    }
    @Test fun arbitraryExceptionContentIsNeverDisplayed(){
        val problem=ConnectionDiagnostics.describe("启动电脑后台",Exception("fixture-private-material ticket=do-not-display"))
        assertFalse(problem.message.contains("fixture-private-material"));assertFalse(problem.message.contains("ticket="))
    }
    @Test fun passphraseAndPublicKeyCannotBeSavedAsPrivateKey(){
        for(value in listOf("fixture-unlock-phrase", "ssh-ed25519 AAAA public", "PK\u0003\u0004zip")){
            assertThrows(IllegalArgumentException::class.java){SshRoute(privateKey=value).validateForConnection()}
        }
    }
    @Test fun directModeCannotPointToThePhonesLoopback(){
        assertThrows(IllegalArgumentException::class.java){SshRoute(useJump=false).validate()}
    }
    @Test fun missingComputerCredentialsAreExplainedBeforeSsh(){
        assertThrows(IllegalArgumentException::class.java){SshRoute(useJump=true,jump=Endpoint("jump.example.invalid",22,"operator","fixture")).validateForConnection()}
    }
}
