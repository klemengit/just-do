package si.home.todoadd

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.view.View
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.Spinner
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import java.io.IOException

class MainActivity : AppCompatActivity() {
    private lateinit var prefs: Prefs
    private lateinit var loginGroup: View
    private lateinit var settingsGroup: View
    private lateinit var status: TextView
    private lateinit var defaultSpinner: Spinner
    private var spinnerLists: List<TodoList> = emptyList()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        prefs = Prefs(this)
        loginGroup = findViewById(R.id.login_group)
        settingsGroup = findViewById(R.id.settings_group)
        status = findViewById(R.id.status)
        defaultSpinner = findViewById(R.id.default_spinner)

        findViewById<EditText>(R.id.server).setText(prefs.server)
        findViewById<EditText>(R.id.username).setText(prefs.username ?: "")
        findViewById<Button>(R.id.login_button).setOnClickListener { login() }
        findViewById<Button>(R.id.logout_button).setOnClickListener { logout() }
        findViewById<Button>(R.id.open_button).setOnClickListener {
            startActivity(QuickAddActivity.intent(this, prefs.resolveDefaultList()?.id))
        }
        findViewById<Button>(R.id.refresh_button).setOnClickListener {
            status.text = "Refreshing..."
            Refresher.refresh(this) { ok ->
                status.text = if (ok) "Updated." else "Could not refresh (offline or logged out)."
                render()
            }
        }
        defaultSpinner.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(p: AdapterView<*>?, v: View?, pos: Int, id: Long) {
                spinnerLists.getOrNull(pos)?.let { prefs.defaultListId = it.id }
            }

            override fun onNothingSelected(p: AdapterView<*>?) {}
        }

        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 1)
        }
    }

    override fun onResume() {
        super.onResume()
        render()
        if (prefs.loggedIn) {
            Refresher.refresh(this) { ok -> if (ok && !isFinishing) render() }
            if (PendingQueue.get(this).size() > 0) SendWorker.enqueue(this)
        }
    }

    private fun render() {
        val loggedIn = prefs.loggedIn
        loginGroup.visibility = if (loggedIn) View.GONE else View.VISIBLE
        settingsGroup.visibility = if (loggedIn) View.VISIBLE else View.GONE
        if (!loggedIn) return
        findViewById<TextView>(R.id.account_text).text = "Logged in as ${prefs.username} on ${prefs.server}"
        val pending = PendingQueue.get(this).size()
        findViewById<TextView>(R.id.pending_text).text =
            if (pending > 0) "$pending item(s) waiting to be sent" else "No items waiting"
        spinnerLists = prefs.lists
        defaultSpinner.adapter = ArrayAdapter(
            this, android.R.layout.simple_spinner_dropdown_item, spinnerLists.map { it.name }
        )
        val idx = spinnerLists.indexOfFirst { it.id == prefs.resolveDefaultList()?.id }
        if (idx >= 0) defaultSpinner.setSelection(idx)
    }

    private fun login() {
        val server = Api.normalizeBase(findViewById<EditText>(R.id.server).text.toString())
        val user = findViewById<EditText>(R.id.username).text.toString().trim()
        val pass = findViewById<EditText>(R.id.password).text.toString()
        if (server.isEmpty() || user.isEmpty() || pass.isEmpty()) {
            status.text = "Fill in server, username and password."
            return
        }
        status.text = "Logging in..."
        val app = applicationContext
        Refresher.background {
            val msg: String? = try {
                val r = Api.login(server, user, pass, Build.MODEL)
                if (r.ok) {
                    val o = org.json.JSONObject(r.body)
                    prefs.server = server
                    prefs.username = o.getJSONObject("user").optString("username", user)
                    prefs.token = o.getString("token")
                    Notifier.clear(app)
                    Refresher.fetch(app, prefs)
                    if (PendingQueue.get(app).size() > 0) SendWorker.enqueue(app)
                    null
                } else if (r.code == 401) "Wrong username or password."
                else r.detail()
            } catch (e: IOException) {
                "Cannot reach the server: ${e.message}"
            } catch (e: Exception) {
                "Login failed: ${e.message}"
            }
            runOnUiThread {
                status.text = msg ?: ""
                findViewById<EditText>(R.id.password).setText("")
                render()
            }
        }
    }

    private fun logout() {
        val server = prefs.server
        val token = prefs.token
        prefs.logout()
        status.text = ""
        render()
        if (token != null) {
            // Best effort: revoke the token on the server.
            Refresher.background {
                try { Api.request(server, "POST", "/api/logout", token, null) } catch (e: IOException) {}
            }
        }
    }
}
