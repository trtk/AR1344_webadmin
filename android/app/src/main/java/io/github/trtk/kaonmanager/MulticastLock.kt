package io.github.trtk.kaonmanager

import android.content.Context
import android.net.wifi.WifiManager

/**
 * Android filters incoming multicast on Wi-Fi unless an app holds a multicast lock. The APs announce
 * themselves by multicast (app/discovery.py), so Python calls [acquire] / [release] around each scan
 * (see android_main.py). Reference-counted: overlapping scans are fine.
 */
object MulticastLock {
    @Volatile
    private var lock: WifiManager.MulticastLock? = null

    fun init(ctx: Context) {
        if (lock != null) return
        synchronized(this) {
            if (lock == null) {
                val wifi = ctx.applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager ?: return
                lock = wifi.createMulticastLock("kaon-discovery").apply { setReferenceCounted(true) }
            }
        }
    }

    @JvmStatic
    fun acquire() {
        runCatching { lock?.acquire() }
    }

    @JvmStatic
    fun release() {
        runCatching { lock?.let { if (it.isHeld) it.release() } }
    }
}
