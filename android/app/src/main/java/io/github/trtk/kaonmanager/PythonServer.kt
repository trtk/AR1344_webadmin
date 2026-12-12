package io.github.trtk.kaonmanager

import android.content.Context
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.io.File

/**
 * The web app's Python server (app/server.py), running inside this process on 127.0.0.1.
 * Its settings are made on the page's Settings tab and take effect at once.
 */
object PythonServer {
    @Volatile
    var port: Int = 0
        private set

    val isRunning get() = port != 0

    private fun module() = Python.getInstance().getModule("android_main")

    /** Blocking (imports Python and paramiko): call from a background thread. Returns the port. */
    @Synchronized
    fun start(ctx: Context): Int {
        if (port != 0) return port
        val app = ctx.applicationContext
        MulticastLock.init(app)
        if (!Python.isStarted()) Python.start(AndroidPlatform(app))
        // config.json (settings) and settings.json (mesh master, auto-sync, LAG, VLANs) live here
        val dataDir = File(app.filesDir, "data").apply { mkdirs() }
        val p = module().callAttr("start", LegacySettings.envJson(app), dataDir.absolutePath, LegacySettings.lastPort(app)).toInt()
        LegacySettings.clear(app)          // imported into config.json (or there was nothing to import)
        LegacySettings.setLastPort(app, p)
        port = p
        return p
    }

    /** A new login session for the WebView (the app has no password login). */
    fun newSession(): String = module().callAttr("new_session").toString()

    val baseUrl get() = "http://127.0.0.1:$port"
}
