package tech.magiyastraha.majorlad

import android.content.Context
import org.json.JSONArray
import java.io.File

/**
 * Переписка на телефоне. Хранится в личной папке приложения: переживает
 * закрытие программы, но не уходит никуда наружу.
 *
 * У ученика это один разговор — его собственный. У преподавателя
 * разговор с каждым учеником лежит в отдельном файле, и при подключении
 * ученика хранилище переключается на его переписку: иначе новый ученик
 * получил бы в нагрузку разговоры с прошлыми.
 */
class ChatStore(private val ctx: Context) {

    private var key = ""
    private var file = File(ctx.filesDir, DEFAULT_FILE)

    // Список трогают и окно, и сетевой поток — под общим замком.
    private val messages = ArrayList<ChatMsg>()

    /** Снимок переписки: по нему рисуется список в окне. */
    val all: List<ChatMsg>
        get() = synchronized(this) { ArrayList(messages) }

    init {
        load()
    }

    /** Переключиться на переписку с этим учеником (пусто — своя). */
    @Synchronized
    fun switchTo(name: String) {
        val next = safeKey(name)
        if (next == key) return
        save()
        key = next
        file = if (next.isEmpty()) File(ctx.filesDir, DEFAULT_FILE)
        else File(ctx.filesDir, "chat-$next.json")
        messages.clear()
        load()
    }

    @Synchronized
    fun add(msg: ChatMsg) {
        messages.add(msg)
        while (messages.size > MAX_MESSAGES) messages.removeAt(0)
        save()
    }

    /**
     * Добавить к сохранённому то, что прислал преподаватель.
     *
     * Одинаковые сообщения узнаются по номеру: у обеих сторон он один и
     * тот же. Без этого история из преподавательского кабинета затирала
     * всё, что ученик успел наговорить без связи.
     */
    @Synchronized
    fun mergeAll(list: List<ChatMsg>) {
        val byId = LinkedHashMap<String, ChatMsg>()
        for (m in messages) if (m.id.isNotEmpty()) byId[m.id] = m
        for (m in list) if (m.id.isNotEmpty()) byId[m.id] = m
        messages.clear()
        messages.addAll(byId.values.sortedBy { it.time })
        while (messages.size > MAX_MESSAGES) messages.removeAt(0)
        save()
    }

    /** Сообщения, начиная с первого в этот день, для заголовка с датой. */
    @Synchronized
    fun page(before: String, limit: Int): Pair<List<ChatMsg>, Boolean> {
        var source: List<ChatMsg> = messages
        if (before.isNotEmpty()) {
            val index = messages.indexOfFirst { it.id == before }
            if (index <= 0) return Pair(emptyList(), false)
            source = messages.subList(0, index)
        }
        val from = maxOf(0, source.size - limit.coerceIn(1, 200))
        val chunk = ArrayList(source.subList(from, source.size))
        return Pair(chunk, from > 0)
    }

    @Synchronized
    private fun load() {
        try {
            if (!file.exists()) return
            val arr = JSONArray(file.readText(Charsets.UTF_8))
            for (i in 0 until arr.length()) {
                val o = arr.optJSONObject(i) ?: continue
                messages.add(ChatMsg.fromJson(o))
            }
        } catch (_: Exception) {
        }
    }

    @Synchronized
    private fun save() {
        try {
            val arr = JSONArray()
            for (m in messages) arr.put(m.toJson())
            val tmp = File(ctx.filesDir, file.name + ".tmp")
            tmp.writeText(arr.toString(), Charsets.UTF_8)
            tmp.renameTo(file)
        } catch (_: Exception) {
        }
    }

    /** Имя файла из имени ученика: без пробелов и косых черт. */
    private fun safeKey(name: String): String =
        name.trim().filter { it.isLetterOrDigit() || it == '-' || it == '_' }.take(40)

    private companion object {
        const val DEFAULT_FILE = "chat.json"
        const val MAX_MESSAGES = 2000
    }
}
