"""Requests linked to the route that answers them (#696)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mimry.commands import cmd_init
from mimry.core.http_routes import _request_path, route_parts
from mimry.indexer import write_index
from mimry.storage import load_pointer


@pytest.fixture
def links(tmp_path, monkeypatch):
    """Index files, return each route link as "caller -> handler". An
    end with no symbol shows its file."""
    root = tmp_path / "repo"
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))

    def build(files: dict[str, str]) -> set[str]:
        for rel, text in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        assert cmd_init(SimpleNamespace(root=root, root_type="repo", skip_graph=True)) == 0
        write_index(root, load_pointer(root))
        index = Path(load_pointer(root)["indexPath"])
        graph = json.loads((index / "graph.json").read_text(encoding="utf-8"))
        names = {
            n["id"]: n["label"] if n["type"] == "symbol" else n["source_file"]
            for n in graph["nodes"]
        }
        return {
            f"{names[e['source']]} -> {names[e['target']]}"
            for e in graph["edges"]
            if e.get("resolved_by") == "route"
            or (e["relation"] == "references" and e["confidence"] == "INFERRED")
        }

    return build


FASTAPI = """from fastapi import APIRouter

router = APIRouter(prefix="/orders")


@router.get("/{order_id}")
def read_order(order_id: int):
    return order_id


@router.post("/{order_id}/refund")
def refund_order(order_id: int):
    return order_id
"""


def test_frontend_calls_reach_the_fastapi_handler(links):
    client = """export async function sendRefund(id: string) {
  return fetch(`/api/orders/${id}/refund`, { method: "POST" });
}
export const loadOrder = (id: string) => api.get<Order>(`${API_URL}/orders/${id}?full=1`);
export function other() {
  return fetch("https://example.com/orders/1");
}
export function wrongMethod(id: string) {
  return fetch(`/api/orders/${id}/refund`);
}
"""
    assert links({"api/orders.py": FASTAPI, "web/client.ts": client}) == {
        "sendRefund -> refund_order",
        "loadOrder -> read_order",
    }


def test_a_mount_in_another_file_gives_the_prefix(links):
    items = "from fastapi import APIRouter\nrouter = APIRouter()\n\n\n@router.get('/{id}')\n"
    files = {
        "app/items.py": items + "def read_item(id):\n    return id\n",
        "app/users.py": items + "def read_user(id):\n    return id\n",
        "app/__init__.py": "",
        "app/main.py": "from fastapi import FastAPI\nfrom app import items, users\n"
        "app = FastAPI()\n"
        "app.include_router(items.router, prefix='/items')\n"
        "app.include_router(users.router, prefix='/users')\n",
        "tests/test_api.py": "def test_item(client):\n    client.get(f'/items/{1}')\n",
    }
    assert links(files) == {"test_item -> read_item"}


def test_express_routes_chains_and_mounts(links):
    files = {
        "server/orders.js": """const router = require("express").Router();
const { showOrder } = require("./handlers");
router.get("/:id", showOrder);
router.route("/:id/lines").post(addLine);
function addLine(req, res) {}
module.exports = router;
""",
        "server/handlers.js": "function showOrder(req, res) {}\nmodule.exports = { showOrder };\n",
        "server/app.js": """const orders = require("./orders");
app.use("/api/orders", orders);
""",
        "web/api.js": """export function load(id) { return axios.get("/api/orders/" + id); }
export function add(id) { return axios({ method: "post", url: `/api/orders/${id}/lines` }); }
""",
    }
    assert links(files) == {"load -> showOrder", "add -> addLine"}


def test_aspnet_attributes_and_minimal_api(links):
    files = {
        "Api/OrdersController.cs": """[ApiController]
[Route("api/[controller]")]
public class OrdersController : ControllerBase {
    [HttpGet("{id:int}")]
    public Order GetOrder(int id) { return null; }
    [HttpPost]
    [Route("{id}/refund")]
    public void Refund(int id) { }
    [HttpGet("/health/live")]
    public void Live() { }
}
""",
        "Api/Program.cs": """public static class Program {
    public static void Map(WebApplication app) {
        var carts = app.MapGroup("/carts");
        carts.MapGet("/{id}/total", CartTotal);
    }
    static int CartTotal(int id) { return id; }
}
""",
        "Web/Client.cs": """public class Client {
    public Task Load(int id) { return http.GetFromJsonAsync<Order>($"api/orders/{id}"); }
    public Task Pay(int id) { return http.PostAsync($"api/orders/{id}/refund", null); }
    public Task Ping() { return http.GetAsync("/health/live"); }
    public Task Total(int id) { return http.GetStringAsync($"/carts/{id}/total"); }
}
""",
    }
    assert links(files) == {
        "Load -> GetOrder",
        "Pay -> Refund",
        "Ping -> Live",
        "Total -> CartTotal",
    }


def test_spring_annotations(links):
    files = {
        "src/main/java/OrderController.java": """@RestController
@RequestMapping("/api/orders")
class OrderController {
    @GetMapping("/{id}")
    Order show(Long id) { return null; }
    @RequestMapping(value = "/{id}/refund", method = RequestMethod.POST)
    void refund(Long id) { }
}
""",
        "src/test/java/OrderControllerTest.java": """class OrderControllerTest {
    void showsOrder() { mvc.perform(get("/api/orders/{id}", 1)); }
    void refunds() { mvc.perform(post("/api/orders/1/refund")); }
}
""",
    }
    assert links(files) == {"showsOrder -> show", "refunds -> refund"}


def test_next_route_files_are_routes(links):
    files = {
        "app/(shop)/api/orders/[id]/route.ts": "export async function GET() {}\n",
        "pages/api/health.ts": "export default function handler(req, res) {}\n",
        "lib/client.ts": """export function load(id) { return fetch(`/api/orders/${id}`); }
export function health() { return fetch("/api/health"); }
""",
    }
    assert links(files) == {"load -> GET", "health -> handler"}


def test_vue_components_send_requests(links):
    page = "<template><p/></template>\n<script setup>\nconst r = await fetch('/orders/1');\n"
    files = {"api/orders.py": FASTAPI, "web/OrderPage.vue": page + "</script>\n"}
    assert links(files) == {"OrderPage -> read_order"}


def test_a_request_with_no_method_is_a_get(links):
    routes = "export async function GET() {}\nexport async function POST() {}\n"
    client = """export function useOrders() { return useSWR("/api/orders", fetcher); }
export function save(isNew) {
  return fetch("/api/orders", { method: isNew ? "POST" : "PUT" });
}
"""
    files = {"app/api/orders/route.ts": routes, "web/orders.ts": client}
    assert links(files) == {"useOrders -> GET"}


def test_a_prefix_that_was_not_found_must_name_the_route(links):
    routes = """from fastapi import APIRouter
router = APIRouter()

@router.get("/{id}/chats")
def note_chats(id): ...

@router.post("/search")
def search_notes(): ...
"""
    client = """export const wrong = (id) => fetch(`/api/analytics/${id}/chats`);
export const right = (id) => fetch(`/api/v1/notes/${id}/chats`);
export const other = () => axios.post("/memories/search");
"""
    assert links({"routers/note.py": routes, "web/a.ts": client}) == {"right -> note_chats"}


def test_a_leading_parameter_does_not_take_a_word(links):
    found = links(
        {
            "api/notes.py": FASTAPI.replace("/{order_id}/refund", "/{note_id}/tags").replace(
                'prefix="/orders"', "prefix=base()"
            ),
            "web/chats.ts": 'export function saveTag() {\n  return api.post("/chats/tags");\n}\n',
            "web/notes.ts": "export function saveNote(id: string) {\n"
            "  return api.post(`/notes/${id}/tags`);\n}\n",
        }
    )
    assert found == {"saveNote -> refund_order"}


def test_one_word_from_server_code_is_another_service(links):
    found = links(
        {
            "api/memories.py": "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n"
            '@router.post("/search")\ndef search_memories():\n    return []\n',
            "api/engine.py": "import requests\n\nfrom settings import BASE\n\n\n"
            'def search_web():\n    return requests.post(f"{BASE}/search")\n',
            "web/memories.ts": "export function searchMemories() {\n"
            '  return api.post("/memories/search");\n}\n',
        }
    )
    assert found == {"searchMemories -> search_memories"}


def test_two_routes_that_fit_equally_give_no_link(links):
    route = "from fastapi import APIRouter\nrouter = APIRouter()\n\n\n"
    files = {
        "a.py": route + "@router.get('/v1/orders')\ndef one():\n    pass\n",
        "b.py": route + "@router.get('/v2/orders')\ndef two():\n    pass\n",
        "web.ts": "export function load() { return fetch('/orders'); }\n",
    }
    assert links(files) == set()


def test_what_is_not_a_request_or_a_route_gives_no_link(links):
    client = """export function go(router, cache) {
  router.push("/orders/1");
  cache.set("/orders/1", 2);
  http.get("/orders/1", () => new Response());
}
"""
    files = {
        "api/orders.py": FASTAPI,
        "web/go.ts": client,
        "tests/fake.py": "@app.get('/ghost/only')\ndef ghost():\n    pass\n",
        "web/ghost.ts": "export function boo() { return fetch('/ghost/only'); }\n",
        "tests/test_other.py": "def test_x(client):\n    client.get('/ghost/only')\n",
    }
    assert links(files) == set()


@pytest.mark.parametrize(
    ("url", "path"),
    [
        ("/api/Orders?x=1#top", "/api/orders"),
        ("http://localhost:8000/orders", "/orders"),
        ("\0/orders/\0", "/orders/{}"),
        ("\0orders", None),
        ("/orders\0", "/orders"),
        ("/\0/\0", None),
        ("https://api.example.com/orders", None),
        ("orders", None),
        ("/" + "a" * 400, None),
    ],
)
def test_request_path(url, path):
    assert _request_path(url, False) == path


@pytest.mark.parametrize(
    ("declared", "parts"),
    [
        ("/orders/:id(\\d+)", ["orders", "{}"]),
        ("/orders/<int:id>", ["orders", "{}"]),
        ("/files/{path:path}", None),
        ("/docs/[...slug]", None),
        ("*", None),
    ],
)
def test_route_parts(declared, parts):
    assert route_parts(declared) == parts
