package si.home.todoadd

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.Handler
import android.os.Looper
import java.util.concurrent.Executors

/** Background refresh of cached lists and stores. Never blocks the UI thread. */
object Refresher {
    private val executor = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())

    fun hasNetwork(ctx: Context): Boolean {
        val cm = ctx.getSystemService(ConnectivityManager::class.java) ?: return false
        val caps = cm.getNetworkCapabilities(cm.activeNetwork) ?: return false
        return caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
    }

    /** Runs a task on the shared background thread. */
    fun background(task: () -> Unit) {
        executor.execute {
            try {
                task()
            } catch (e: Exception) {
                android.util.Log.w("TodoAdd", "background task failed", e)
            }
        }
    }

    /** Fetches lists and stores if logged in and online. `onDone(true)` runs on the main thread after a successful refresh. */
    fun refresh(ctx: Context, onDone: ((Boolean) -> Unit)? = null) {
        val app = ctx.applicationContext
        executor.execute {
            var ok = false
            try {
                val prefs = Prefs(app)
                if (prefs.loggedIn && hasNetwork(app)) {
                    ok = fetch(app, prefs)
                }
            } catch (e: Exception) {
                android.util.Log.w("TodoAdd", "refresh failed", e)
            }
            if (onDone != null) main.post { onDone(ok) }
        }
    }

    /** Blocking fetch; call from a background thread only. */
    fun fetch(app: Context, prefs: Prefs): Boolean {
        val base = prefs.server
        val token = prefs.token ?: return false
        val lists = Api.request(base, "GET", "/api/lists", token, null)
        if (lists.code == 401) {
            Notifier.loginNeeded(app)
            return false
        }
        if (!lists.ok) return false
        prefs.lists = Models.parseLists(lists.body)
        val stores = Api.request(base, "GET", "/api/stores", token, null)
        if (stores.ok) prefs.stores = Models.parseStores(stores.body)
        AddWidgetProvider.updateAll(app)
        return true
    }
}
