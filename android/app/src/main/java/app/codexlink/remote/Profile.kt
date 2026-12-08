package app.codexlink.remote

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.net.URI
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec
import org.json.JSONArray
import org.json.JSONObject

data class Endpoint(val host:String,val port:Int,val user:String,val password:String="") {
    val identity get()="$user@$host:$port"
    fun json()=JSONObject().put("host",host).put("port",port).put("user",user).put("password",password)
    companion object {fun from(value:JSONObject)=Endpoint(value.getString("host"),value.getInt("port"),value.getString("user"),value.optString("password"))}
}
private val configurationId = Regex("[a-z][a-z0-9_-]{0,39}")
private val gatewayId = Regex("[a-f0-9]{20,64}")

data class SshRoute(
    val id: String = "default",
    val label: String = "直连 SSH",
    val jump: Endpoint = Endpoint("", 22, ""),
    val target: Endpoint = Endpoint("", 22, ""),
    val useJump: Boolean = false,
    val privateKey: String = "",
    val passphrase: String = "",
    val remember: Boolean = false,
    val preinstalled: Boolean = false
) {
    val identity get() = "${if (useJump) jump.identity else "direct"}|${target.identity}"
    internal val targetKeyAlias get() = if (useJump) "via:${jump.host}:${jump.port}|${target.identity}" else target.identity
    internal val hostKeyAliases get() = if (useJump) listOf(jump.identity, targetKeyAlias) else listOf(targetKeyAlias)
    fun validate() {
        require(label.isNotBlank() && label.length <= 32 && label.none{ it.isISOControl() }){"请填写连接方式名称（最多 32 字）"}
        require(configurationId.matches(id)){"连接方式标识无效"}
        for(endpoint in if(useJump)listOf(jump,target) else listOf(target)) {
            require(endpoint.host.isNotBlank()&&endpoint.host.length<=253&&endpoint.host.none{it.isWhitespace()||it in "'/\\\u0000\r\n"}){"服务器地址格式无效"}
            require(endpoint.user.matches(Regex("[A-Za-z0-9_.-]{1,64}"))){"SSH 用户名格式无效"}
            require(endpoint.port in 1..65535){"SSH 端口需在 1–65535 之间"}
        }
        if(!useJump)require(target.host !in listOf("127.0.0.1","localhost","::1")){
            "回环地址只能用于跳板后的目标。直连请输入可访问的 SSH 地址"
        }
        if(privateKey.isNotBlank())SshKeyInput.normalize(privateKey)
    }
    fun validateForConnection(){
        validate()
        require(privateKey.isNotBlank()||target.password.isNotEmpty()){"请先导入电脑 SSH 私钥文件"}
        require(!useJump||privateKey.isNotBlank()||jump.password.isNotEmpty()){"请先导入用于跳板的 SSH 私钥"}
    }
    fun persisted():SshRoute = if(remember)this else copy(jump=jump.copy(password=""),
        target=target.copy(password=""),privateKey="",passphrase="")

    fun withTransientAuth(running:SshRoute?):SshRoute =
        if(!remember && running!=null && running.id==id && running.identity==identity)
            copy(jump=jump.copy(password=running.jump.password),target=target.copy(password=running.target.password),
                privateKey=running.privateKey,passphrase=running.passphrase)
        else this

    fun json()=JSONObject().put("id",id).put("label",label).put("jump",jump.json()).put("target",target.json())
        .put("useJump",useJump).put("privateKey",privateKey).put("passphrase",passphrase)
        .put("remember",remember).put("preinstalled",preinstalled)

    companion object {
        fun from(value:JSONObject)=SshRoute(
            id=value.optString("id","default"),label=value.optString("label","SSH"),
            jump=Endpoint.from(value.getJSONObject("jump")),target=Endpoint.from(value.getJSONObject("target")),
            useJump=value.optBoolean("useJump",true),privateKey=value.optString("privateKey"),
            passphrase=value.optString("passphrase"),remember=value.optBoolean("remember",false),
            preinstalled=value.optBoolean("preinstalled",false))

        fun fromLegacy(value:JSONObject):SshRoute {
            val route=from(value)
            val title=when {
                route.useJump -> "SSH 跳板"
                else -> "直连 SSH"
            }
            return route.copy(id="default",label=title)
        }
    }
}

data class Profile(
    val label:String="我的电脑",
    val id:String="computer",
    val enabled:Boolean=true,
    val expectedHost:String="",
    val readOnly:Boolean=false,
    val routes:List<SshRoute> = listOf(SshRoute()),
    val selectedRouteId:String="default"
) {
    val route get() = routes.first{it.id==selectedRouteId}
    val gatewayIdentity get() = expectedHost

    internal fun sameAppliedConnection(applied: Profile): Boolean =
        id == applied.id && enabled == applied.enabled && route == applied.route &&
            gatewayIdentity == applied.gatewayIdentity && readOnly == applied.readOnly

    fun validateHost() {
        require(label.isNotBlank() && label.length<=80 && label.none{it.isISOControl()}){"请填写电脑名称"}
        require(configurationId.matches(id)){"主机配置标识无效"}
        require(routes.size in 1..MAX_ROUTES && routes.map{it.id}.toSet().size==routes.size &&
            routes.any{it.id==selectedRouteId}){"连接方式配置有误"}
        require(gatewayIdentity.isEmpty() || gatewayId.matches(gatewayIdentity)){"网关主机标识格式无效"}
        if(routes.size>1 || routes.any{it.preinstalled})
            require(gatewayId.matches(gatewayIdentity)){"请填写此电脑的网关主机标识"}
    }

    fun validateForConnection() {
        validateHost()
        route.validateForConnection()
    }

    fun saveRoute(value:SshRoute,select:Boolean):Profile {
        value.validate()
        val updated=if(routes.any{it.id==value.id})routes.map{if(it.id==value.id)value else it} else routes+value
        require(updated.count{it.label.equals(value.label,ignoreCase=true)}==1){"此电脑已有同名连接方式"}
        return copy(routes=updated,selectedRouteId=if(select)value.id else selectedRouteId).also{it.validateHost()}
    }

    fun removeRoute(routeId:String):Profile {
        val remainder=routes.filterNot{it.id==routeId}
        require(remainder.isNotEmpty()){"请至少保留一种连接方式"}
        return copy(routes=remainder,selectedRouteId=if(selectedRouteId==routeId)remainder.first().id else selectedRouteId,
            expectedHost=gatewayIdentity)
    }

    fun withTransientAuth(running:Profile?):Profile {
        if(running==null||running.id!=id)return this
        return copy(routes=routes.map{saved->saved.withTransientAuth(running.routes.find{it.id==saved.id})})
    }

    fun json():JSONObject {
        val savedRoutes=routes.map{it.persisted()}
        // Keep the selected route readable by the previous flat configuration decoder.
        return savedRoutes.first{it.id==selectedRouteId}.json().put("id",id).put("label",label)
            .put("enabled",enabled).put("expectedHost",gatewayIdentity).put("readOnly",readOnly)
            .put("routes",JSONArray(savedRoutes.map{it.json()})).put("selectedRouteId",selectedRouteId)
    }

    companion object {
        const val MAX_ROUTES=6

        fun from(value:JSONObject):Profile {
            val entries=value.optJSONArray("routes")
            require(entries!=null || !value.has("routes"))
            val routes=if(entries!=null){
                require(entries.length() in 1..MAX_ROUTES)
                (0 until entries.length()).map{SshRoute.from(entries.getJSONObject(it))}
            }else listOf(SshRoute.fromLegacy(value))
            return Profile(value.optString("label","我的电脑"),value.optString("id","computer"),
                value.optBoolean("enabled",true),value.optString("expectedHost"),value.optBoolean("readOnly",false),
                routes,value.optString("selectedRouteId",routes.first().id)).also{
                it.validateHost()
            }
        }
    }
}

class ProfileStore(context:Context) {
    companion object {
        internal const val MAX_HOSTS = 5
        private const val IMPORTED_PIN_PREFIX = "imported-ssh-pin/"
        private val pinChanges = Any()
    }

    private val preferences=context.getSharedPreferences("codex-link-private",Context.MODE_PRIVATE)
    private val confirmedPins = rememberedHostPins(context)

    internal fun savedHostPin(alias: String): String? =
        confirmedPins.getString(alias, null) ?: preferences.getString(IMPORTED_PIN_PREFIX + alias, null)

    internal fun rememberHostPin(alias: String, fingerprint: String): Boolean = synchronized(pinChanges) {
        savedHostPin(alias)?.let { return@synchronized it == fingerprint }
        confirmedPins.edit().putString(alias, fingerprint).commit()
    }

    internal fun saveRestoredProfiles(profiles: List<Profile>, pins: Map<String, String>): Boolean =
        synchronized(pinChanges) {
            if (pins.any { (alias, fingerprint) -> savedHostPin(alias)?.let { it != fingerprint } == true })
                return@synchronized false
            writeProfiles(profiles, pins)
            true
        }
    private fun key():SecretKey {
        val store=KeyStore.getInstance("AndroidKeyStore").apply{load(null)}
        (store.getKey("codex-link-profiles-v1",null) as? SecretKey)?.let{return it}
        if(preferences.contains("profile")||preferences.contains("additional-hosts"))throw IllegalStateException("安全密钥不可用，已保留原有加密配置")
        return KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES,"AndroidKeyStore").apply {
            init(KeyGenParameterSpec.Builder("codex-link-profiles-v1",KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build())
        }.generateKey()
    }
    private fun encrypt(value:String):String {
        val cipher=Cipher.getInstance("AES/GCM/NoPadding").apply{init(Cipher.ENCRYPT_MODE,key())}
        val bytes=cipher.doFinal(value.toByteArray(Charsets.UTF_8))
        return Base64.encodeToString(cipher.iv+bytes,Base64.NO_WRAP)
    }
    private fun decrypt(encoded:String):String {
        val bytes=Base64.decode(encoded,Base64.NO_WRAP)
        require(bytes.size>28)
        val cipher=Cipher.getInstance("AES/GCM/NoPadding").apply{
            init(Cipher.DECRYPT_MODE,key(),GCMParameterSpec(128,bytes.copyOfRange(0,12)))
        }
        return String(cipher.doFinal(bytes.copyOfRange(12,bytes.size)),Charsets.UTF_8)
    }
    fun saveAll(profiles:List<Profile>) = writeProfiles(profiles, emptyMap())

    private fun writeProfiles(profiles: List<Profile>, pins: Map<String, String>) {
        check(profiles.size in 1..MAX_HOSTS && profiles.first().id=="computer" &&
            profiles.map{it.id}.toSet().size==profiles.size){"主机配置有重复"}
        profiles.forEach{it.validateHost()}
        val primary=encrypt(profiles.first().json().toString())
        val extras=JSONArray(profiles.drop(1).map{it.json()})
        val editor = preferences.edit().putString("profile",primary)
            .putString("additional-hosts",encrypt(extras.toString()))
        for ((alias, fingerprint) in pins) editor.putString(IMPORTED_PIN_PREFIX + alias, fingerprint)
        check(editor.commit()){"无法保存加密配置"}
    }
    fun loadAll():List<Profile> = try {
        val primary=preferences.getString("profile",null)?.let{Profile.from(JSONObject(decrypt(it))).copy(id="computer")}
            ?: Profile()
        val extras=preferences.getString("additional-hosts",null)?.let{JSONArray(decrypt(it))} ?: JSONArray()
        require(extras.length()<MAX_HOSTS)
        (listOf(primary)+(0 until extras.length()).map{Profile.from(extras.getJSONObject(it))}).also{
            require(it.map{host->host.id}.toSet().size==it.size)
        }
    } catch(error:Exception){
        throw IllegalStateException("无法解密已保存的配置，原数据已保留。请检查手机安全设置。")
    }
}
object NavigationPolicy {
    fun taskPage(candidate:String,sessionUrl:String?):Boolean=try{
        val uri=URI(candidate);val expected=URI(sessionUrl?:"")
        uri.scheme=="http"&&uri.host=="127.0.0.1"&&uri.userInfo==null&&uri.port in 1..65535&&uri.port==expected.port
    }catch(error:Exception){false}
    fun canReturnFromMedia(current: String?, previous: String?, sessionUrl: String?): Boolean =
        current != null && previous != null &&
            mediaPage(current, sessionUrl) && taskPage(previous, sessionUrl) && URI(previous).rawPath == "/"

    fun mediaPage(candidate:String,sessionUrl:String?):Boolean =
        taskPage(candidate,sessionUrl) && URI(candidate).rawPath == "/api/media"

    fun external(candidate:String):Boolean=try{val uri=URI(candidate);uri.scheme in listOf("http","https")&&!uri.host.isNullOrEmpty()&&uri.rawUserInfo==null&&(uri.port==-1||uri.port in 1..65535)}catch(error:Exception){false}
}
