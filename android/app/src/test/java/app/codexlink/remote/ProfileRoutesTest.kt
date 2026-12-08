package app.codexlink.remote

import org.junit.Assert.*
import org.junit.Test

class ProfileRoutesTest {
    private val fixture = Profile(expectedHost="ab".repeat(10),
        routes=listOf(SshRoute(target=Endpoint("workstation.example.invalid",22,"operator"))))
    private val frp = SshRoute(
        id="frp", label="FRP", useJump=false, target=Endpoint("relay.example.invalid", 20222, "computer"))

    @Test fun selectingAnotherRouteKeepsTheComputerIdentity() {
        val original=fixture
        val selected=original.saveRoute(frp, select=true)
        assertEquals(original.id, selected.id)
        assertEquals(fixture.gatewayIdentity, selected.gatewayIdentity)
        assertEquals(frp, selected.route)
        assertEquals(original.route, selected.copy(selectedRouteId=original.route.id).route)
        assertEquals(listOf("直连 SSH","FRP"),selected.routes.map{it.label})
    }

    @Test fun removingASelectedMethodKeepsTheRemainingMethod() {
        val both=fixture.saveRoute(frp,select=true)
        val onlyFrp=both.removeRoute("default")
        assertEquals(frp,onlyFrp.route)
        assertEquals(both.gatewayIdentity,onlyFrp.gatewayIdentity)
        assertThrows(IllegalArgumentException::class.java){onlyFrp.removeRoute("frp")}
        assertEquals("default",both.removeRoute("frp").selectedRouteId)
    }

    @Test fun alternateMethodsNeedAStableServerIdentityAndUniqueNames() {
        val generic=Profile(id="another-host",routes=listOf(frp.copy(id="default")))
        val another=frp.copy(id="another-route",label="另一条线路",target=Endpoint("other.example.invalid",22,"computer"))
        assertThrows(IllegalArgumentException::class.java){generic.saveRoute(another,select=false)}
        val paired=generic.copy(expectedHost="ab".repeat(10)).saveRoute(another,select=false)
        assertEquals("default",paired.selectedRouteId)
        assertThrows(IllegalArgumentException::class.java){paired.saveRoute(another.copy(label="frp"),select=false)}
    }

    @Test fun transientCredentialsStayWithTheOriginalRouteAndEndpoint() {
        val oldRoute=frp.copy(privateKey="fixture-private-key",passphrase="fixture-unlock",
            target=frp.target.copy(password="fixture-password"))
        val stored=oldRoute.persisted()
        assertEquals("",stored.privateKey)
        assertEquals("",stored.passphrase)
        assertEquals("",stored.target.password)
        assertEquals(oldRoute,stored.withTransientAuth(oldRoute))
        val edited=stored.copy(target=stored.target.copy(port=21022))
        assertEquals(edited,edited.withTransientAuth(oldRoute))
        val otherRoute=stored.copy(id="other")
        assertEquals(otherRoute,otherRoute.withTransientAuth(oldRoute))
        assertEquals(oldRoute.copy(remember=true),oldRoute.copy(remember=true).persisted())
    }
}
