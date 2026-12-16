import subprocess
import sys
import unittest

COUNT = """
import asyncio, sys
from importlib.abc import MetaPathFinder
import llmswitch.network
searches = []
class Watch(MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        searches.append(name)
sys.meta_path.insert(0, Watch())
from httpcore._synchronization import current_async_library
async def main():
    return [current_async_library() for _ in range(3)]
found = asyncio.run(main())
print(found == ["asyncio"] * 3, searches.count("sniffio"))
"""


class MissingModuleTest(unittest.TestCase):
    def test_httpcore_does_not_search_the_disk_for_a_missing_module_on_every_request(self) -> None:
        done = subprocess.run([sys.executable, "-c", COUNT], capture_output=True, text=True, check=True)
        self.assertEqual(done.stdout.split(), ["True", "0"])


if __name__ == "__main__":
    unittest.main()
