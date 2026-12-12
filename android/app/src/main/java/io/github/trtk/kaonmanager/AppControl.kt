package io.github.trtk.kaonmanager

import android.app.Activity
import android.content.Intent
import android.os.Process
import android.view.View
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat

/** Pad the root view so content stays clear of the status/navigation bars, cutouts and the keyboard. */
fun applySystemBarInsets(root: View) {
    ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
        val b = insets.getInsets(
            WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout() or WindowInsetsCompat.Type.ime(),
        )
        v.setPadding(b.left, b.top, b.right, b.bottom)
        WindowInsetsCompat.CONSUMED
    }
}

/** Start over in a new process, so the Python server picks up a changed configuration. */
fun restartApp(activity: Activity) {
    KeepAliveService.stop(activity)
    activity.startActivity(
        Intent(activity, RestartActivity::class.java)
            .putExtra(RestartActivity.EXTRA_PID, Process.myPid())
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
    )
    // RestartActivity (own process) kills this one and opens MainActivity again
}

/** Stop the server and any running change, and leave. */
fun quitApp(activity: Activity) {
    KeepAliveService.stop(activity)
    activity.finishAndRemoveTask()
    Process.killProcess(Process.myPid())
}
