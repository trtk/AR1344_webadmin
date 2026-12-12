package io.github.trtk.kaonmanager

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.util.Log
import android.view.Menu
import android.view.MenuItem
import android.view.View
import android.webkit.CookieManager
import android.webkit.JsResult
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.ProgressBar
import android.widget.TextView
import androidx.activity.OnBackPressedCallback
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import com.google.android.material.appbar.MaterialToolbar
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import kotlin.concurrent.thread

class MainActivity : AppCompatActivity() {
    private lateinit var web: WebView
    private lateinit var statusPanel: View
    private lateinit var progress: ProgressBar
    private lateinit var statusText: TextView
    private lateinit var statusDetail: TextView
    private lateinit var statusButtons: View
    private var loginRedirects = 0

    private val notifPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { }

    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge()
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        applySystemBarInsets(findViewById(R.id.root))
        setSupportActionBar(findViewById<MaterialToolbar>(R.id.toolbar))

        web = findViewById(R.id.web)
        statusPanel = findViewById(R.id.status_panel)
        progress = findViewById(R.id.progress)
        statusText = findViewById(R.id.status_text)
        statusDetail = findViewById(R.id.status_detail)
        statusButtons = findViewById(R.id.status_buttons)
        // a failed start leaves Python half imported, so only a new process helps
        findViewById<Button>(R.id.btn_retry).setOnClickListener {
            if (PythonServer.isRunning) { showProgress(); loadApp() } else restartApp(this)
        }
        setUpWebView()

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (web.canGoBack()) web.goBack() else confirmQuit()
            }
        })
        askNotificationPermissionOnce()
        startServer()
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun setUpWebView() {
        web.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true          // the page keeps the chosen master in localStorage
            allowFileAccess = false
            allowContentAccess = false
            setSupportMultipleWindows(false)
            setGeolocationEnabled(false)
        }
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val url = request.url
                if (!isLocal(url)) {                       // never browse away inside the app
                    runCatching { startActivity(Intent(Intent.ACTION_VIEW, url)) }
                    return true
                }
                if (url.path == "/login") {                 // session gone (expired / "Sign out"): sign in again
                    if (++loginRedirects > 3) {
                        showError("Sign-in to the local server keeps failing.", null)
                        return true
                    }
                    view.post { loadApp() }
                    return true
                }
                return false
            }

            override fun onPageFinished(view: WebView, url: String) {
                if (Uri.parse(url).path == "/") {
                    loginRedirects = 0
                    // There is no login inside the app: hide the web page's "Sign out"
                    view.evaluateJavascript(
                        "(function(){var s=document.createElement('style');" +
                            "s.textContent='#logout{display:none!important}';document.head.appendChild(s);})()", null,
                    )
                }
                web.visibility = View.VISIBLE
                statusPanel.visibility = View.GONE
            }
        }
        web.webChromeClient = object : WebChromeClient() {
            override fun onJsAlert(view: WebView, url: String, message: String, result: JsResult): Boolean {
                MaterialAlertDialogBuilder(this@MainActivity)
                    .setMessage(message)
                    .setPositiveButton(R.string.ok) { _, _ -> result.confirm() }
                    .setOnCancelListener { result.confirm() }
                    .show()
                return true
            }

            override fun onJsConfirm(view: WebView, url: String, message: String, result: JsResult): Boolean {
                MaterialAlertDialogBuilder(this@MainActivity)
                    .setMessage(message)
                    .setPositiveButton(R.string.ok) { _, _ -> result.confirm() }
                    .setNegativeButton(R.string.cancel) { _, _ -> result.cancel() }
                    .setOnCancelListener { result.cancel() }
                    .show()
                return true
            }
        }
    }

    private fun isLocal(url: Uri) =
        url.scheme == "http" && url.host == "127.0.0.1" && url.port == PythonServer.port

    private fun startServer() {
        showProgress()
        thread(name = "python-start") {
            val error = runCatching { PythonServer.start(this) }.exceptionOrNull()
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                if (error != null) {
                    Log.e(TAG, "server start failed", error)
                    showError(getString(R.string.start_failed), error.message ?: error.toString())
                } else {
                    KeepAliveService.start(this)
                    loadApp()
                }
            }
        }
    }

    /** Give the WebView a fresh session cookie and open the page. */
    private fun loadApp() {
        val token = runCatching { PythonServer.newSession() }.getOrElse {
            showError(getString(R.string.start_failed), it.message ?: it.toString())
            return
        }
        val cookies = CookieManager.getInstance()
        cookies.setCookie(PythonServer.baseUrl, "km_session=$token; Path=/") {
            cookies.flush()
            web.loadUrl(PythonServer.baseUrl + "/")
        }
    }

    private fun showProgress() {
        statusPanel.visibility = View.VISIBLE
        progress.visibility = View.VISIBLE
        statusText.setText(R.string.starting)
        statusDetail.visibility = View.GONE
        statusButtons.visibility = View.GONE
    }

    private fun showError(title: String, detail: String?) {
        web.visibility = View.INVISIBLE
        statusPanel.visibility = View.VISIBLE
        progress.visibility = View.GONE
        statusText.text = title
        statusDetail.text = detail.orEmpty()
        statusDetail.visibility = if (detail.isNullOrBlank()) View.GONE else View.VISIBLE
        statusButtons.visibility = View.VISIBLE
    }

    override fun onCreateOptionsMenu(menu: Menu): Boolean {
        menuInflater.inflate(R.menu.main, menu)
        return true
    }

    override fun onOptionsItemSelected(item: MenuItem): Boolean = when (item.itemId) {
        R.id.action_reload -> {
            if (PythonServer.isRunning) loadApp() else restartApp(this); true
        }
        R.id.action_settings -> { openSettings(); true }
        R.id.action_quit -> { confirmQuit(); true }
        else -> super.onOptionsItemSelected(item)
    }

    /** The settings are a tab of the page (the first start opens it by itself). */
    private fun openSettings() {
        if (PythonServer.isRunning) web.evaluateJavascript("location.hash='settings'", null)
    }

    private fun confirmQuit() {
        MaterialAlertDialogBuilder(this)
            .setMessage(R.string.quit_confirm)
            .setPositiveButton(R.string.quit) { _, _ -> quitApp(this) }
            .setNegativeButton(R.string.cancel, null)
            .show()
    }

    private fun askNotificationPermissionOnce() {
        if (Build.VERSION.SDK_INT < 33) return
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED) return
        val prefs = getSharedPreferences("ui", MODE_PRIVATE)
        if (prefs.getBoolean("asked_notifications", false)) return
        prefs.edit().putBoolean("asked_notifications", true).apply()
        notifPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
    }

    override fun onDestroy() {
        if (::web.isInitialized) web.destroy()
        super.onDestroy()
    }

    companion object {
        private const val TAG = "KaonManager"
    }
}
