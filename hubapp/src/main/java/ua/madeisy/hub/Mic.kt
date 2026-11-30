package ua.madeisy.hub

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.io.ByteArrayOutputStream
import java.io.IOException
import kotlin.math.sqrt

/**
 * Запис голосової команди для хаба: 16 кГц, моно, PCM16 — як робить панель у браузері.
 * Зупиняється сам: 1,2 с тиші після слів або 8 с загалом (або [stop] — повторне натискання кнопки).
 */
class Mic {
    @Volatile private var stopFlag = false
    @Volatile var recording = false
        private set

    fun stop() { stopFlag = true }

    @SuppressLint("MissingPermission")   // дозвіл перевіряє MainActivity перед викликом
    suspend fun record(): ByteArray = withContext(Dispatchers.IO) {
        if (recording) throw IOException("Вже слухаю")
        stopFlag = false
        val rate = 16000
        val min = AudioRecord.getMinBufferSize(rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        val r = AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION, rate, AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT, maxOf(min, rate * 2))
        if (r.state != AudioRecord.STATE_INITIALIZED) { r.release(); throw IOException("Мікрофон недоступний") }
        val out = ByteArrayOutputStream(rate * 2 * 4)
        val buf = ShortArray(rate / 10)          // 100 мс
        val bytes = ByteArray(buf.size * 2)
        var heard = false
        var quietMs = 0
        var noise = 0.01
        val t0 = System.currentTimeMillis()
        recording = true
        try {
            r.startRecording()
            while (!stopFlag) {
                val n = r.read(buf, 0, buf.size)
                if (n <= 0) { if (n < 0) throw IOException("Помилка мікрофона ($n)"); continue }
                var sum = 0.0
                for (i in 0 until n) {
                    val s = buf[i].toInt()
                    sum += (s / 32768.0) * (s / 32768.0)
                    bytes[i * 2] = (s and 0xFF).toByte()
                    bytes[i * 2 + 1] = ((s shr 8) and 0xFF).toByte()
                }
                out.write(bytes, 0, n * 2)
                val rms = sqrt(sum / n)
                val elapsed = System.currentTimeMillis() - t0
                if (elapsed < 300) noise = maxOf(noise, rms)           // перші 0,3 с — рівень шуму
                if (rms > maxOf(0.02, noise * 2.5)) { heard = true; quietMs = 0 } else quietMs += n * 1000 / rate
                if ((heard && quietMs > 1200) || elapsed > 8000) break
            }
        } finally {
            recording = false
            runCatching { r.stop() }
            r.release()
        }
        if (!heard) throw IOException("Нічого не почув — натисни мікрофон і скажи, напр., «увімкни світло»")
        out.toByteArray()
    }
}
