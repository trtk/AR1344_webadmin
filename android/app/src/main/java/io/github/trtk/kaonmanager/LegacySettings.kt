package io.github.trtk.kaonmanager

import android.content.Context
import org.json.JSONObject

/**
 * The settings of app versions up to 13, which had a native settings screen. They are handed to the
 * Python server once, which imports them into its config.json (Settings page) and then they are deleted.
 * Also keeps the port the server last listened on.
 */
object LegacySettings {
    private fun prefs(ctx: Context) = ctx.getSharedPreferences("ap_config", Context.MODE_PRIVATE)

    private val KEYS = listOf(
        "auto_hosts", "hosts", "ap_user", "ap_password", "master", "ssh_enabled", "ssh_hosts", "ssh_user",
        "ssh_password", "ssh_escape", "grouping_wait", "sync_wait", "poll_seconds",
    )

    /** The old settings as the former environment variables, or "{}" if there are none. */
    fun envJson(ctx: Context): String {
        val p = prefs(ctx)
        val hosts = p.getString("hosts", "").orEmpty()
        val auto = p.getBoolean("auto_hosts", false)
        if (!auto && hosts.isBlank()) return "{}"
        fun str(k: String) = p.getString(k, "").orEmpty()
        return JSONObject().apply {
            put("AP_HOSTS", if (auto) "auto" else hosts)
            put("AP_USER", str("ap_user"))
            put("AP_PASSWORD", str("ap_password"))
            put("MASTER_HOST", str("master"))
            put("SSH_ENABLED", if (p.getBoolean("ssh_enabled", true)) "1" else "0")
            put("SSH_HOSTS", str("ssh_hosts"))
            put("SSH_USER", str("ssh_user"))
            put("SSH_PASSWORD", str("ssh_password"))
            put("SSH_SHELL_ESCAPE", str("ssh_escape"))
            if (p.contains("grouping_wait")) put("GROUPING_WAIT", p.getInt("grouping_wait", 300).toString())
            if (p.contains("sync_wait")) put("SYNC_WAIT", p.getInt("sync_wait", 300).toString())
            if (p.contains("poll_seconds")) put("POLL_SECONDS", p.getInt("poll_seconds", 15).toString())
        }.toString()
    }

    /** Remove the old settings (they hold the AP password) once the server has its own copy. */
    fun clear(ctx: Context) {
        val e = prefs(ctx).edit()
        KEYS.forEach { e.remove(it) }
        e.apply()
    }

    /** Port the server last listened on, reused so the WebView origin (and its localStorage) stays the same. */
    fun lastPort(ctx: Context) = prefs(ctx).getInt("last_port", 18080)
    fun setLastPort(ctx: Context, port: Int) = prefs(ctx).edit().putInt("last_port", port).apply()
}
