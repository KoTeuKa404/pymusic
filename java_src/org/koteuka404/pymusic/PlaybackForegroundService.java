package org.koteuka404.pymusic;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.util.Log;

/** Same-process foreground service for the existing PyMusic audio session.
 * It owns no decoder, polling thread, network request or second notification.
 * All service state is serialized on Android's main looper.
 */
public final class PlaybackForegroundService extends Service {
    private static final String TAG = "PyMusicPlayback";
    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static final int NOTIFICATION_ID = 4242;
    private static final String CHANNEL = "pymusic_player";
    private static boolean wanted;
    private static boolean starting;
    private static PlaybackForegroundService instance;
    private static Notification latest;

    private static void onMain(Runnable task) {
        if (Looper.myLooper() == Looper.getMainLooper()) {
            task.run();
        } else {
            MAIN.post(task);
        }
    }

    public static void setPlaybackActive(Context context, boolean active) {
        final Context app = context.getApplicationContext();
        onMain(() -> {
            wanted = active;
            if (!active) {
                if (instance != null) instance.demote();
                // If a start is pending, onStartCommand must still satisfy
                // Android's foreground-start deadline before stopping.
                return;
            }
            if (instance != null || starting) return;
            try {
                starting = true;
                Intent intent = new Intent(app, PlaybackForegroundService.class);
                if (Build.VERSION.SDK_INT >= 26) app.startForegroundService(intent);
                else app.startService(intent);
            } catch (RuntimeException error) {
                starting = false;
                Log.w(TAG, "Foreground start refused: " + error.getClass().getSimpleName());
            }
        });
    }

    public static void rememberNotification(Notification notification) {
        onMain(() -> latest = notification);
    }

    private Notification fallbackNotification() {
        NotificationManager manager = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (Build.VERSION.SDK_INT >= 26 && manager != null
                && manager.getNotificationChannel(CHANNEL) == null) {
            manager.createNotificationChannel(new NotificationChannel(
                    CHANNEL, "PyMusic Player", NotificationManager.IMPORTANCE_LOW));
        }
        Notification.Builder builder = Build.VERSION.SDK_INT >= 26
                ? new Notification.Builder(this, CHANNEL) : new Notification.Builder(this);
        builder.setSmallIcon(android.R.drawable.ic_media_play)
                .setContentTitle("PyMusic")
                .setContentText("Preparing audio")
                .setCategory(Notification.CATEGORY_TRANSPORT)
                .setOnlyAlertOnce(true)
                .setOngoing(true)
                .setShowWhen(false);
        Intent open = getPackageManager().getLaunchIntentForPackage(getPackageName());
        if (open != null) {
            open.setAction("org.koteuka404.pymusic.OPEN_PLAYER");
            int flags = PendingIntent.FLAG_UPDATE_CURRENT;
            if (Build.VERSION.SDK_INT >= 23) flags |= PendingIntent.FLAG_IMMUTABLE;
            builder.setContentIntent(PendingIntent.getActivity(this, 4243, open, flags));
        }
        return builder.build();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        starting = false;
        instance = this;
        try {
            Notification notification = latest != null ? latest : fallbackNotification();
            if (Build.VERSION.SDK_INT >= 29) {
                startForeground(NOTIFICATION_ID, notification,
                        ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK);
            } else {
                startForeground(NOTIFICATION_ID, notification);
            }
            Log.i(TAG, "Media playback foreground active");
            if (!wanted) demote();
        } catch (RuntimeException error) {
            Log.e(TAG, "Foreground promotion failed: " + error.getClass().getSimpleName());
            if (instance == this) instance = null;
            stopSelf(startId);
        }
        // Never resurrect a dead Python player on system restart.
        return START_NOT_STICKY;
    }

    private void demote() {
        // Detach the existing media card so the user can still resume.
        if (Build.VERSION.SDK_INT >= 24) stopForeground(STOP_FOREGROUND_DETACH);
        else stopForeground(false);
        if (instance == this) instance = null;
        stopSelf();
        Log.i(TAG, "Media playback foreground inactive");
    }

    @Override
    public void onDestroy() {
        if (instance == this) instance = null;
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
