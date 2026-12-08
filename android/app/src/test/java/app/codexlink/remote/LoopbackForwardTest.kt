package app.codexlink.remote

import com.jcraft.jsch.JSch
import java.net.Socket
import org.junit.Assert.*
import org.junit.Test

class LoopbackForwardTest{
    @Test fun disconnectedSshCannotReleaseHttpPortBeforeRetirement(){
        val session=JSch().getSession("fixture","127.0.0.1",22)
        val forward=LoopbackForward(session,12345)
        val port=forward.port
        try{
            Socket("127.0.0.1",port).use{it.soTimeout=2000
                assertTrue(it.getInputStream().bufferedReader().readLine().contains("503"))}
            val lease=forward.lease()
            forward.close()
            // An in-flight native HTTP operation still owns the old port.
            Socket("127.0.0.1",port).use{it.soTimeout=2000
                assertTrue(it.getInputStream().bufferedReader().readLine().contains("503"))}
            lease.close()
            // Once released, the port may immediately belong to a different
            // socket. Verify our owned listener, rather than a new connection.
            val listenerField=forward.javaClass.getDeclaredField("listener").apply{isAccessible=true}
            assertTrue((listenerField.get(forward) as java.net.ServerSocket).isClosed)
            assertThrows(IllegalStateException::class.java){forward.lease()}
        }finally{forward.close()}
    }
}
