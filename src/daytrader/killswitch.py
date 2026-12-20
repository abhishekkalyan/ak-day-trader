"""Kill switch: blocks new orders until a human clears it.

State is a flag file, so it survives restarts. Engaged means the file exists.
Nothing in the code clears it automatically.
"""
import os


class KillSwitch:
    def __init__(self, path):
        self.path = path

    def is_engaged(self):
        return os.path.exists(self.path)

    def reason(self):
        try:
            with open(self.path) as f:
                return f.read()
        except OSError:
            return None

    def engage(self, reason="engaged"):
        with open(self.path, "w") as f:
            f.write(reason)

    def clear(self):
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass
