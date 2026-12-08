package app.codexlink.remote

import org.junit.Assert.*
import org.junit.Test

class NavigationPolicyTest{
    @Test fun onlyExactForwardedOrigin(){
        val origin="http://127.0.0.1:34123"
        assertTrue(NavigationPolicy.taskPage("$origin/api/session",origin))
        for(url in listOf("http://127.0.0.1:34124/","http://localhost:34123/","https://127.0.0.1:34123/","http://evil@127.0.0.1:34123/","file:///etc/passwd","javascript:alert(1)","http://127.0.0.1:34123.evil.invalid/"))assertFalse(url,NavigationPolicy.taskPage(url,origin))
    }
    @Test fun externalLinksRequireWebScheme(){
        assertTrue(NavigationPolicy.external("https://example.com/report"))
        for(url in listOf("intent://example","javascript:alert(1)","file:///tmp/a","https://user:password@example.com/","data:text/html,test"))assertFalse(url,NavigationPolicy.external(url))
    }
    @Test fun onlyReturnsFromRawMediaToCurrentWorkbench(){
        val origin="http://127.0.0.1:34123"
        val media="$origin/api/media?thread=test&path=example.png"
        assertTrue(NavigationPolicy.canReturnFromMedia(media,"$origin/?thread=test",origin))
        for(previous in listOf(null,"about:blank","$origin/api/session","http://127.0.0.1:34124/","https://example.com/"))
            assertFalse(previous,NavigationPolicy.canReturnFromMedia(media,previous,origin))
        assertFalse(NavigationPolicy.canReturnFromMedia(media,"$origin/",null))
        assertFalse(NavigationPolicy.canReturnFromMedia("$origin/api/session","$origin/",origin))
        assertFalse(NavigationPolicy.canReturnFromMedia("http://127.0.0.1:34124/api/media","$origin/",origin))
    }
    @Test fun configurationRejectsShellAndInvalidEndpoints(){
        val configured = SshRoute(target=Endpoint("workstation.example.invalid", 22, "operator"))
        configured.validate()
        assertThrows(IllegalArgumentException::class.java){SshRoute().validate()}
        for(host in listOf("bad host","server\ncommand","foo'bar","/tmp/a")){
            assertThrows(IllegalArgumentException::class.java){SshRoute(target=Endpoint(host,22,"computer")).validate()}
        }
        assertThrows(IllegalArgumentException::class.java){SshRoute(target=Endpoint("host",0,"user")).validate()}
    }
    @Test fun pinsUseSha256KnownShape(){
        assertEquals("SHA256:47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU",HostPins.fingerprint(byteArrayOf()))
    }
}
