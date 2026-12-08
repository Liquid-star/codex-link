package app.codexlink.remote

import android.content.Intent
import java.nio.ByteBuffer
import java.security.SecureRandom
import javax.crypto.Cipher
import javax.crypto.SecretKeyFactory
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.PBEKeySpec
import javax.crypto.spec.SecretKeySpec
import org.json.JSONArray
import org.json.JSONObject

/** Version 1 of the portable backup, shared by the official and preview packages. */
internal object ProfileBackup {
    const val MIN_PASSPHRASE = 12
    const val MAX_PASSPHRASE = 128
    const val MIME_TYPE = "application/octet-stream"
    const val FILE_NAME = "Codex-Link.cdxconfig"
    const val MAX_FILE_BYTES = 4 * 1024 * 1024
    private const val SALT_BYTES = 16
    private const val NONCE_BYTES = 12
    private const val TAG_BYTES = 16
    private const val ROUNDS = 600_000
    private val prefix = "Codex Link config\u0000\u0001".toByteArray(Charsets.US_ASCII)
    private val headerBytes = prefix.size + SALT_BYTES + NONCE_BYTES
    private val fingerprintPattern = Regex("SHA256:[A-Za-z0-9+/]{43}")

    fun export(store: ProfileStore, password: CharArray): ByteArray {
        val profiles = store.loadAll()
        val pins = JSONObject()
        for (alias in profiles.flatMap { it.routes }.flatMap { it.hostKeyAliases }.toSet()) {
            val fingerprint = store.savedHostPin(alias)
            if (fingerprint != null && fingerprintPattern.matches(fingerprint)) pins.put(alias, fingerprint)
        }
        val data = JSONObject().put("profiles", JSONArray(profiles.map { it.json() }))
            .put("hostPins", pins).toString().toByteArray(Charsets.UTF_8)
        return try {
            seal(data, password)
        } finally {
            data.fill(0)
        }
    }

    fun createDocument() = Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
        .setType(MIME_TYPE).putExtra(Intent.EXTRA_TITLE, FILE_NAME)

    fun selectDocument() = Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
        .setType("*/*")

    fun decode(encrypted: ByteArray, password: CharArray): SavedProfiles {
        val plain = open(encrypted, password)
        return try {
            checkJsonDepth(plain)
            val data = JSONObject(Charsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(plain)).toString())
            val entries = data.getJSONArray("profiles")
            require(entries.length() in 1..ProfileStore.MAX_HOSTS)
            val profiles = (0 until entries.length()).map { index ->
                val profile = Profile.from(entries.getJSONObject(index))
                profile.copy(routes = profile.routes.map { route ->
                    route.persisted().also { it.validate() }
                })
            }
            require(profiles.first().id == "computer" && profiles.map { it.id }.toSet().size == profiles.size)
            val aliases = profiles.flatMap { it.routes }.flatMap { it.hostKeyAliases }.toSet()
            val saved = data.getJSONObject("hostPins")
            require(saved.length() <= aliases.size)
            val pins = saved.keys().asSequence().associateWith { alias ->
                require(alias in aliases)
                saved.getString(alias).also { require(fingerprintPattern.matches(it)) }
            }
            SavedProfiles(profiles, pins)
        } finally {
            plain.fill(0)
        }
    }

    private fun checkJsonDepth(bytes: ByteArray) {
        var depth = 0
        var quoted = false
        var escape = false
        for (byte in bytes) {
            val character = byte.toInt()
            if (quoted) {
                if (escape) escape = false
                else if (character == 92) escape = true
                else if (character == 34) quoted = false
            } else {
                when (character) {
                    34 -> quoted = true
                    91, 123 -> require(++depth <= 10)
                    93, 125 -> require(--depth >= 0)
                }
            }
        }
        require(depth == 0 && !quoted)
    }

    fun seal(plain: ByteArray, password: CharArray): ByteArray {
        require(password.size in MIN_PASSPHRASE..MAX_PASSPHRASE)
        require(plain.isNotEmpty() && plain.size <= MAX_FILE_BYTES - headerBytes - TAG_BYTES)
        val random = SecureRandom()
        val salt = ByteArray(SALT_BYTES).also(random::nextBytes)
        val nonce = ByteArray(NONCE_BYTES).also(random::nextBytes)
        val header = prefix + salt + nonce
        return header + cipher(Cipher.ENCRYPT_MODE, password, salt, nonce, header).doFinal(plain)
    }

    fun open(encrypted: ByteArray, password: CharArray): ByteArray {
        require(password.size in MIN_PASSPHRASE..MAX_PASSPHRASE)
        require(encrypted.size in (headerBytes + TAG_BYTES + 1)..MAX_FILE_BYTES &&
            encrypted.copyOfRange(0, prefix.size).contentEquals(prefix))
        val saltEnd = prefix.size + SALT_BYTES
        val header = encrypted.copyOfRange(0, headerBytes)
        val salt = header.copyOfRange(prefix.size, saltEnd)
        val nonce = header.copyOfRange(saltEnd, headerBytes)
        return cipher(Cipher.DECRYPT_MODE, password, salt, nonce, header)
            .doFinal(encrypted, headerBytes, encrypted.size - headerBytes)
    }

    private fun cipher(mode: Int, password: CharArray, salt: ByteArray, nonce: ByteArray, header: ByteArray): Cipher {
        val spec = PBEKeySpec(password, salt, ROUNDS, 256)
        val key = try {
            SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256").generateSecret(spec).encoded
        } finally {
            spec.clearPassword()
        }
        return try {
            Cipher.getInstance("AES/GCM/NoPadding").apply {
                init(mode, SecretKeySpec(key, "AES"), GCMParameterSpec(TAG_BYTES * 8, nonce))
                updateAAD(header)
            }
        } finally {
            key.fill(0)
        }
    }
}

internal data class SavedProfiles(val profiles: List<Profile>, val hostPins: Map<String, String>)

internal fun mergeImportedProfiles(current: List<Profile>, incoming: List<Profile>): List<Profile> {
    val merged = current.associateByTo(linkedMapOf()) { it.id }
    val incomingIds = incoming.mapTo(hashSetOf()) { it.id }
    val incomingIdentityCount = incoming.groupingBy { it.gatewayIdentity }.eachCount()
    for (profile in incoming) {
        val identity = profile.gatewayIdentity
        val matchingHost = if (profile.id !in merged && identity.isNotEmpty() && incomingIdentityCount[identity] == 1) {
            current.singleOrNull { it.id != "computer" && it.gatewayIdentity == identity }
                ?.takeIf { it.id !in incomingIds }
        } else null
        val localId = matchingHost?.id ?: profile.id
        merged[localId] = profile.copy(id = localId)
    }
    return merged.values.toList()
}
