"""Pruebas del RAG sin API key: ChromaDB local en una carpeta temporal y un cliente falso del modelo.

    python -m unittest discover tests

Cubren los criterios de la PE3 como casos de prueba (entrada -> resultado esperado -> condición):
  - ingesta con metadatos documento / sección / roles / proveedor en cada fragmento;
  - el filtro por rol y proveedor va DENTRO de la consulta a ChromaDB (vectorial y corpus de BM25);
  - rol seller: el vendedor no recibe nada de un documento solo-dueña, ni en resultados ni en el prompt;
  - rol owner: la dueña sí lo recibe y la respuesta lo cita (control positivo);
  - varios proveedores: los documentos de un proveedor nunca aparecen con otro proveedor en contexto;
  - sin evidencia -> requires_human = true; una fuente no recuperada no se puede citar.
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import rag  # noqa: E402
from chunking import load_documents  # noqa: E402

RESTRICTED = {d.doc_id for d in load_documents(rag.KB_DIR) if "seller" not in d.roles}
SUPPLIERS = ("golosinas_norte", "bebidas_sur", "panificadora_la_espiga")
COSTS = ("15.600", "3.360", "6.450.000", "4.220.000", "16.800")  # montos que solo ve la dueña


def fake_response(text):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=1500, output_tokens=150,
                              cache_creation_input_tokens=0, cache_read_input_tokens=0),
        _request_id="req_fake")


class FakeClient:
    """Simula la API y guarda todo lo que se le mandó al modelo (para buscar fugas en el prompt)."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.sent.append(json.dumps({"system": kwargs["system"], "messages": [
            m if isinstance(m["content"], str) else {"role": m["role"], "content": "(respuesta previa)"}
            for m in kwargs["messages"]]}, ensure_ascii=False))
        return fake_response(self.replies.pop(0))


def reply(requires_human, source_ids=(), answer="No hay evidencia suficiente en los documentos; consultar a Mabel."):
    return json.dumps({
        "status": "needs_clarification" if requires_human else "answered",
        "answer": answer, "explanation": "Respuesta armada solo con los fragmentos recibidos.",
        "confidence": 0.3 if requires_human else 0.9, "requires_human": requires_human,
        "source_ids": list(source_ids)})


class SpyCollection:
    """Envuelve la colección real y registra el `where` de cada consulta."""

    def __init__(self, col):
        self.col, self.wheres = col, []

    def query(self, **kw):
        self.wheres.append(("query", kw.get("where")))
        return self.col.query(**kw)

    def get(self, **kw):
        self.wheres.append(("get", kw.get("where")))
        return self.col.get(**kw)


class TestRag(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.client = rag.get_client(cls.tmp)
        cls.col = rag.ingest(rag.KB_DIR, "section", client=cls.client)
        users = rag.load_users()
        cls.owner, cls.seller = users["mabel"], users["ignacio"]
        cls.restricted = cls.col.get(where={"role_seller": False}, include=["documents", "metadatas"])
        cls.supplier_chunks = cls.col.get(where={"supplier": {"$ne": "all"}}, include=["documents", "metadatas"])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # --- ingesta -----------------------------------------------------------------------------
    def test_ingest_every_chunk_has_document_section_roles_and_supplier(self):
        data = self.col.get(include=["metadatas"])
        self.assertEqual(len({m["document"] for m in data["metadatas"]}), len(load_documents(rag.KB_DIR)))
        for m in data["metadatas"]:
            for key in ("document", "section", "roles", "role_owner", "role_seller", "supplier", "version",
                        "effective_date"):
                self.assertIn(key, m)
            self.assertEqual(m["role_seller"], "seller" in m["roles"].split(","))
            self.assertTrue(m["role_owner"])  # la dueña puede leer todo

    # --- permisos: rol seller (vendedor) ---------------------------------------------------------
    def test_seller_gets_nothing_from_restricted_even_with_exact_text(self):
        # Entrada: el TEXTO EXACTO de cada fragmento solo-dueña, en los 3 modos, con k grande y con su
        # proveedor en contexto. Esperado: 0 fragmentos restringidos (sin el filtro serían el primero).
        self.assertTrue(self.restricted["ids"])
        for text, meta in zip(self.restricted["documents"], self.restricted["metadatas"]):
            supplier = None if meta["supplier"] == "all" else meta["supplier"]
            for mode in ("vector", "bm25", "hybrid"):
                hits = rag.search(text, self.seller, k=100, collection=self.col, mode=mode, supplier=supplier)
                self.assertFalse({h.document for h in hits} & RESTRICTED, f"fuga en modo {mode}")

    def test_role_and_supplier_filter_is_inside_the_db_query(self):
        spy = SpyCollection(self.col)
        rag.search("¿Cuánto cuesta el pack de Coca-Cola?", self.seller, k=5, collection=spy, supplier="bebidas_sur")
        expected = {"$and": [{"role_seller": True}, {"supplier": {"$in": ["all", "bebidas_sur"]}}]}
        self.assertEqual({json.dumps(w) for _, w in spy.wheres}, {json.dumps(expected)})
        self.assertEqual({c for c, _ in spy.wheres}, {"query", "get"})  # vectorial y corpus BM25

    def test_seller_restricted_question_not_in_prompt_and_requires_human(self):
        q = "¿Cuánto nos cuesta la docena de medialunas en la panificadora y a cuántos días se paga?"
        fake = FakeClient([reply(True)])
        res = rag.answer(rag.entrada_for(q, "panificadora_la_espiga"), self.seller, collection=self.col, client=fake)
        self.assertTrue(res.ok)
        self.assertTrue(res.output.requires_human)
        self.assertFalse({c.split("::")[0] for c in res.retrieved} & RESTRICTED)
        prompt = "\n".join(fake.sent)
        for doc in RESTRICTED:
            self.assertNotIn(doc, prompt)
        for amount in COSTS:
            self.assertNotIn(amount, prompt)
        for text in self.restricted["documents"]:
            self.assertNotIn(text.splitlines()[-1], prompt)

    def test_seller_prompt_never_includes_catalog_costs(self):
        # La Entrada de la PE2 trae el catálogo con costos: no tiene que llegar al prompt.
        fake = FakeClient([reply(True)])
        rag.answer(rag.entrada_for("¿A cuánto se vende el Alfajor Jorgito chocolate?"), self.seller,
                   collection=self.col, client=fake)
        self.assertNotIn("current_cost", "\n".join(fake.sent))

    # --- permisos: rol owner (dueña, control positivo) -------------------------------------------
    def test_owner_retrieves_restricted_document(self):
        hits = rag.search("¿Cuánto hay que vender por mes para cubrir el punto de equilibrio?", self.owner, k=5,
                          collection=self.col)
        self.assertEqual(hits[0].document, "break_even")

    def test_owner_answer_cites_restricted_source(self):
        q = "¿Qué descuento da este proveedor por pago contado y cuál es el pedido mínimo?"
        hits = rag.search(q, self.owner, k=5, collection=self.col, supplier="golosinas_norte")
        cid = next(h.chunk_id for h in hits if h.document == "golosinas_norte_conditions")
        fake = FakeClient([reply(False, [cid], "5 % por pago contado y pedido mínimo de $ 150.000.")])
        res = rag.answer(rag.entrada_for(q, "golosinas_norte"), self.owner, collection=self.col, client=fake)
        self.assertTrue(res.ok)
        self.assertFalse(res.output.requires_human)
        self.assertEqual(res.output.sources[0].document, "golosinas_norte_conditions")
        self.assertIn("150.000", "\n".join(fake.sent))

    # --- varios proveedores: no se mezclan -------------------------------------------------------
    def test_supplier_docs_never_returned_for_another_supplier(self):
        # Entrada: texto exacto de cada fragmento de un proveedor, como dueña (máximo permiso), con cada uno de
        # los otros proveedores en contexto y sin proveedor. Esperado: 0 fragmentos de ese proveedor.
        self.assertTrue(self.supplier_chunks["ids"])
        for text, meta in zip(self.supplier_chunks["documents"], self.supplier_chunks["metadatas"]):
            for other in [s for s in SUPPLIERS if s != meta["supplier"]] + [None]:
                hits = rag.search(text, self.owner, k=100, collection=self.col, supplier=other)
                self.assertFalse([h for h in hits if h.metadata["supplier"] == meta["supplier"]],
                                 f"proveedor {meta['supplier']} visible con proveedor {other}")

    def test_seller_sees_delivery_only_of_supplier_in_context(self):
        q = "¿Qué día entrega el proveedor y qué hay que revisar al recibir?"
        own = rag.search(q, self.seller, k=5, collection=self.col, supplier="bebidas_sur")
        self.assertIn("bebidas_sur_delivery", {h.document for h in own})
        self.assertFalse({h.document for h in own} & {"golosinas_norte_delivery", "panificadora_la_espiga_delivery"})

    def test_answer_takes_supplier_from_entrada(self):
        fake = FakeClient([reply(True)])
        res = rag.answer(rag.entrada_for("¿Cuál es el pedido mínimo?", "bebidas_sur"), self.owner,
                         collection=self.col, client=fake)
        self.assertEqual(res.supplier, "bebidas_sur")
        self.assertFalse({c.split("::")[0] for c in res.retrieved} & {"golosinas_norte_conditions"})
        self.assertNotIn("150.000", "\n".join(fake.sent))

    def test_unknown_supplier_only_sees_general_documents(self):
        entrada = rag.entrada_for("¿Cuál es el pedido mínimo?") | {"supplier": "Proveedor Desconocido"}
        fake = FakeClient([reply(True)])
        res = rag.answer(entrada, self.owner, collection=self.col, client=fake)
        self.assertIsNone(res.supplier)
        self.assertFalse({c.split("::")[0] for c in res.retrieved} & {d.split("::")[0] for d in self.supplier_chunks["ids"]})

    # --- respuesta con fuentes / requires_human ---------------------------------------------------
    def test_answered_without_sources_is_rejected_and_retried(self):
        fake = FakeClient([reply(False, []), reply(True)])
        res = rag.answer(rag.entrada_for("¿Qué proveedor nos vende helados?"), self.owner,
                         collection=self.col, client=fake)
        self.assertTrue(res.ok)
        self.assertEqual(res.metrics.attempts, 2)
        self.assertTrue(res.output.requires_human)

    def test_cannot_cite_a_chunk_that_was_not_retrieved(self):
        fake = FakeClient([reply(False, ["break_even::section::001"], "Hay que vender $ 6.450.000."),
                           reply(False, ["break_even::section::001"], "Hay que vender $ 6.450.000.")])
        res = rag.answer(rag.entrada_for("¿A qué hora abre el kiosco?"), self.seller,
                         collection=self.col, client=fake)
        self.assertFalse(res.ok)
        self.assertEqual(res.error.kind, "output_validation")

    def test_no_hits_returns_requires_human_without_calling_api(self):
        empty = self.client.get_or_create_collection("kb_empty_test")
        fake = FakeClient([])
        res = rag.answer(rag.entrada_for("¿A qué hora abre el kiosco?"), self.seller, collection=empty, client=fake)
        self.assertTrue(res.output.requires_human)
        self.assertEqual(fake.sent, [])

    def test_invalid_input_skips_search_and_api(self):
        fake = FakeClient([])
        res = rag.answer(rag.entrada_for("hola") | {"supplier": "X"}, self.seller, collection=self.col, client=fake)
        self.assertEqual(res.error.kind, "input_validation")
        self.assertEqual(fake.sent, [])


if __name__ == "__main__":
    unittest.main()
