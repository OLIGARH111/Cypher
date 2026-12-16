import unittest

from jarvis_backend.brain.voice_stream import FirstVoiceClause


class FirstClauseTests(unittest.TestCase):
    def test_long_clause_releases_before_answer_finishes(self):
        first = "Это достаточно длинная первая часть ответа с полезной информацией для пользователя,"
        formatter = FirstVoiceClause()
        self.assertEqual(formatter.push(first), first)
        self.assertEqual(formatter.push(" а подробности позже"), "\nа подробности позже")
        self.assertEqual(formatter.push(", и ещё"), ", и ещё")

    def test_chunk_boundaries_do_not_change_result(self):
        text = "Длинная часть ответа " * 5 + ", затем продолжение. И ещё."
        expected = FirstVoiceClause().push(text)
        for width in range(1, len(text)):
            formatter = FirstVoiceClause()
            actual = "".join(formatter.push(text[i:i+width]) for i in range(0, len(text), width))
            self.assertEqual(actual, expected)
        self.assertEqual(expected.replace("\n", " "), text)

    def test_short_sentences_numbers_and_code_unchanged(self):
        samples = ["Хорошо, сэр. Вот ответ.", "Да. " + "слово " * 20 + ", ещё",
                   "слово " * 20 + "3,14", "```" + "код " * 30 + ", дальше```",
                   "[" + "ссылка " * 20 + ", текст](https://example.com)"]
        for text in samples:
            formatter = FirstVoiceClause()
            self.assertEqual("".join(formatter.push(c) for c in text), text)
