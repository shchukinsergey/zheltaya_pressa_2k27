"""Create a private migration snapshot from the original Mac bot."""
import ast, os, re, sqlite3, sys
from pathlib import Path

os.umask(0o077)
src, dest = (Path(arg).resolve() for arg in sys.argv[1:])
if Path(__file__).resolve().parent in dest.parents:
    raise SystemExit("Выбери папку вне репозитория")
tree = ast.parse((src/'bot.py').read_text(encoding='utf8'))
handles = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
               and getattr(n.targets[0], 'id', '') == 'HANDLES')
user = re.search(r'https://t.me/(\w+)\?start=', (src/'Приглашения.txt').read_text()).group(1)
dest.parent.mkdir(parents=True, exist_ok=True)
original = sqlite3.connect((src/'game.sqlite').as_uri()+'?mode=ro', uri=True)
dest.touch(exist_ok=False)
copy = sqlite3.connect(dest)
original.backup(copy)
original.close()
names, targets = zip(*copy.execute("SELECT name,target FROM guests"))
if len(names)!=len(handles) or set(names)!=set(targets) or set(names)!=set(handles):
    raise SystemExit("Проверь список игроков")
with copy:
    copy.execute("CREATE TABLE participant_handles(name TEXT PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE)")
    copy.executemany("INSERT INTO participant_handles VALUES (?,?)", handles.items())
    copy.execute("CREATE TABLE bot_settings(bot_name TEXT)")
    copy.execute("INSERT INTO bot_settings VALUES (?)", (user,))
if copy.execute('pragma integrity_check').fetchone()!=('ok',):
    raise SystemExit("Ошибка проверки базы")
copy.close()
print("Копия готова. Участников",len(names))
