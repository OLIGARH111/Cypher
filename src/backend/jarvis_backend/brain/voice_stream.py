"""Expose the first long clause to the desktop's existing sentence player."""


class FirstVoiceClause:
    def __init__(self):
        self.length = 0
        self.previous = ""
        self.finished = False

    def push(self, text: str) -> str:
        if self.finished:
            return text
        result = []
        for char in text:
            if not self.finished:
                # Leave code and Markdown links to the desktop's existing cleaner.
                if char in "`[":
                    self.finished = True
                elif char.isspace() and self.previous in ".!?…\n" and self.previous:
                    self.finished = True
                elif char.isspace() and self.previous in ",;:" and self.length >= 80:
                    char = "\n"
                    self.finished = True
                self.length += 1
                self.previous = char
            result.append(char)
        return "".join(result)
