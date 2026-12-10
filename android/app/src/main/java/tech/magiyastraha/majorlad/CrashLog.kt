package tech.magiyastraha.majorlad

import java.io.File
import java.io.PrintWriter
import java.io.StringWriter
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Стек падения в файл crash.log.
 *
 * Android обычно показывает «Приложение остановлено» и ничего не
 * оставляет для разбора. Преподаватель просит у ученика журналы — без
 * этого файла в них не будет причины обрыва.
 *
 * Файл лежит рядом с журналом работы, во внутренней папке программы, и
 * уходит наружу только по просьбе преподавателя.
 */
object CrashLog {
    private const val MAX_BYTES = 512L * 1024

    private var file: File? = null

    /** Начать запись стеков. Старый обработчик остаётся: телефон должен
     *  по-прежнему показать своё «приложение остановлено». */
    fun install(dir: File, header: String) {
        if (file != null) return
        val target = File(dir, "crash.log")
        file = target
        val previous = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { thread, error ->
            write(target, header, thread, error)
            try {
                previous?.uncaughtException(thread, error)
            } catch (_: Exception) {
            }
        }
    }

    fun current(): File? = file

    private fun write(target: File, header: String, thread: Thread, error: Throwable) {
        try {
            target.parentFile?.mkdirs()
            // Файл не должен расти без конца: держим только последнее падение.
            if (target.length() > MAX_BYTES) target.delete()
            val stack = StringWriter()
            error.printStackTrace(PrintWriter(stack))
            val time = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US)
                .format(Date())
            target.appendText(
                "\n===== $time | $header =====\n" +
                    "поток: ${thread.name}\n" + stack + "\n",
                Charsets.UTF_8)
        } catch (_: Exception) {
        }
    }
}
