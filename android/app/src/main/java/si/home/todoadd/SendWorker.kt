package si.home.todoadd

import android.content.Context
import android.util.Log
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.ExistingWorkPolicy
import androidx.work.ForegroundInfo
import androidx.work.OutOfQuotaPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import java.io.IOException
import java.util.concurrent.TimeUnit

/** Sends every pending item to POST /api/items. */
class SendWorker(ctx: Context, params: WorkerParameters) : Worker(ctx, params) {

    /** Needed for expedited work on Android < 12, which runs as a foreground service. */
    override fun getForegroundInfo(): ForegroundInfo = Notifier.sendingForeground(applicationContext)

    override fun doWork(): Result {
        val prefs = Prefs(applicationContext)
        val queue = PendingQueue.get(applicationContext)
        var transientFailure = false
        var authFailure = false

        while (!isStopped) {
            val batch = queue.snapshot()
            if (batch.isEmpty()) break
            var progressed = false
            for (item in batch) {
                if (isStopped) return Result.retry()
                val token = prefs.token
                if (token.isNullOrEmpty() || prefs.server.isEmpty()) {
                    authFailure = true
                    break
                }
                try {
                    val r = Api.postItem(prefs.server, token, item)
                    when {
                        r.ok -> {
                            queue.remove(item.id)
                            progressed = true
                        }
                        r.code == 401 -> {
                            authFailure = true
                            break
                        }
                        r.code in DROP_CODES -> {
                            Log.w(TAG, "Dropping ${item.id} (${item.text}): ${r.code} ${r.detail()}")
                            queue.remove(item.id)
                            progressed = true
                        }
                        else -> transientFailure = true // 5xx, 408, 429, other: try again later
                    }
                } catch (e: IOException) {
                    transientFailure = true
                    break // offline or server down: stop this round
                }
            }
            if (authFailure || !progressed) break
        }

        if (authFailure) {
            // Keep the items. Retrying cannot help until the user logs in again.
            Notifier.loginNeeded(applicationContext)
            return Result.success()
        }
        return if (transientFailure) Result.retry() else Result.success()
    }

    companion object {
        private const val TAG = "TodoAdd"
        private val DROP_CODES = setOf(400, 403, 404, 422)
        private const val WORK_NAME = "send-pending"

        /** Queues a unique send job. Safe to call often. */
        fun enqueue(ctx: Context) {
            val request = OneTimeWorkRequestBuilder<SendWorker>()
                .setConstraints(
                    Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()
                )
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
                // Run now even if the app is idle or in a Samsung "sleeping" bucket.
                .setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
                .build()
            // APPEND_OR_REPLACE: never cancel a send in flight; a new item queued
            // meanwhile gets its own run after it.
            WorkManager.getInstance(ctx.applicationContext)
                .enqueueUniqueWork(WORK_NAME, ExistingWorkPolicy.APPEND_OR_REPLACE, request)
        }
    }
}
