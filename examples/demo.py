# Demo of the Python client. Run it while `cheesedb serve` is running.
# Usage: python3 examples/demo.py <admin token>
import sys
sys.path.insert(0, __import__("os").path.join(__import__("os").path.dirname(__file__), "..", "src"))
from cheesedb import Admin, Client

URL = "http://127.0.0.1:7700"
token = Admin(URL, sys.argv[1]).create_agent("demo")   # a new agent, token shown once
db = Client(URL, token)

allergy = db.add_lot("user_message", "I am allergic to peanuts")
page = db.add_lot("web_page", "Spice Garden: our satay sauce is peanut-free")
m1 = db.remember("The user is allergic to peanuts", [[allergy]])
m2 = db.remember("Spice Garden's satay has no peanuts", [[page]])
safe = db.remember("The satay at Spice Garden is safe for the user", [[m1, m2]])

print("live memories:", db.active())
print("would recall page removes:", db.would_recall(page, "fair").removed, "(m2 and safe)")
fix = db.add_lot("user_message", "that page was wrong, satay has peanuts")
db.recall(page, "fair", "retract_and_erase", because=fix)
print("live memories after recall:", db.active(), "(only m1 left)")
it = db.get(page)
print("page: alive =", it.alive, "| recalled because lot", it.recalled_because, "| text =", it.text)
print("chain ok:", db.verify()[:16], "...")
