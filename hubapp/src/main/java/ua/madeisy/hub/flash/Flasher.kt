package ua.madeisy.hub.flash

import android.content.Context
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONObject

/**
 * Прошивка плати, вставленої в телефон (USB-OTG), — замість Web Serial, якого в додатку немає.
 * Прошивку бере панель у хаба (fw_get), як і в браузері; сюди приходить уже готовий образ.
 */
class Flasher(private val ctx: Context) {
    private var port: UsbLoaderPort? = null
    private var loader: EspLoader? = null
    private var jtag = false
    private var autoReset = true

    /** Знайти плату, перевести в режим прошивки, визначити чип. */
    suspend fun open(say: (String) -> Unit): JSONObject = withContext(Dispatchers.IO) {
        close()
        val d = UsbFlash.drivers(ctx).firstOrNull()
            ?: throw FlashException("Плату не знайдено. Під'єднай її до телефона кабелем через OTG-перехідник.")
        if (!UsbFlash.requestPermission(ctx, d.device)) throw FlashException("Немає дозволу на USB-пристрій")
        val p = UsbFlash.open(ctx, d)
        port = p
        jtag = UsbFlash.isUsbJtag(d)
        val l = EspLoader(p) {}
        loader = l
        say("Підключаюсь до плати (${UsbFlash.describe(d)})…")
        var ok = l.connect(true, jtag)
        autoReset = ok
        if (!ok) {
            // адаптер без DTR/RTS — користувач сам тримає BOOT (GPIO0 на GND) і натискає RESET
            say("Затисни BOOT і натисни RESET на платі…")
            val until = System.currentTimeMillis() + 20_000
            while (!ok && System.currentTimeMillis() < until) ok = l.connect(false, false, 1)
        }
        if (!ok) throw FlashException("Плата не відповідає. Затисни BOOT, натисни RESET і спробуй ще раз.")
        val c = l.detectChip()
        JSONObject().put("chip", c.label).put("usb", UsbFlash.describe(d))
    }

    /** Записати повний образ з адреси 0. [erase] — ще й стерти блок налаштувань плати. */
    suspend fun write(image: ByteArray, erase: Boolean, board: String, progress: (String, Int) -> Unit) =
        withContext(Dispatchers.IO) {
            val l = loader ?: throw FlashException("Спершу підключи плату")
            val chip = l.detectChip()
            if (chip != Chip.ESP8266 && !jtag) {
                // міст USB-UART можна прискорити
                runCatching { l.changeBaud(460800) }.onFailure { port?.setBaud(115200); l.sync() }
            }
            l.prepareFlash()
            progress("Прошиваю…", 20)
            l.flash(image, 0) { f -> progress("Прошиваю… ${(f * 100).toInt()}%", 20 + (f * 78).toInt()) }
            if (erase) {
                // повний образ уже затирає NVS (проміжки в ньому заповнені 0xFF); лишається блок налаштувань IoT
                val addr = when (board) { "esp8266" -> 0x3FB000; "esp01" -> 0xFB000; else -> 0x290000 }
                if (image.size <= addr) {
                    progress("Стираю старі налаштування…", 99)
                    l.flash(ByteArray(4096) { 0xFF.toByte() }, addr) {}
                }
            }
            if (autoReset) l.hardReset() else l.runApp()
            progress("Готово", 100)
        }

    fun close() {
        port?.close()
        port = null
        loader = null
    }
}
