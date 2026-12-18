"""Coleta do Hedge sem contrato com estado em memória."""

from copy import deepcopy
import unittest
from unittest.mock import Mock

# Reusa as dependências simuladas dos testes de Hedge com contrato.
import test_contract_batch_flow  # noqa: F401
from app.agents.standalone_hedge import StandaloneHedge


class StandaloneHedgeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.flow = StandaloneHedge("teste")
        self.data = {}
        self.flow.load = Mock(side_effect=lambda: deepcopy(self.data))
        self.flow.save = Mock(side_effect=lambda value: self.data.update(deepcopy(value)))
        self.flow.clear = Mock(side_effect=self.data.clear)

    async def handle(self, message):
        return await self.flow.handle(message, has_permission=True)

    async def test_btg_sale_collects_level_ndf_and_expiry(self):
        self.assertIn("nível", await self.handle("Aron, lança um hedge de duas vendas na BTG."))
        self.assertIn("NDF", await self.handle("215,50"))
        self.assertIn("mês", await self.handle("sim"))
        self.assertIn("ano", await self.handle("março"))
        summary = await self.handle("2027")
        for line in ("BTGPactual", "Operação: Venda", "Lotes: 2", "Nível: 215,50",
                     "NDF: Sim", "MAR/2027", "Confirma"):
            self.assertIn(line, summary)
        self.assertIn("configuração da integração", await self.handle("sim"))

    async def test_unknown_broker_is_requested_and_buy_is_kept(self):
        question = await self.handle("Lançar hedge de 3 compras na Desconhecida")
        self.assertIn("corretora válida", question)
        self.assertIn("corretora válida", await self.handle("BTG errado"))
        self.assertIn("nível", await self.handle("BTG Pactual"))
        self.assertEqual(self.data["side"], "compra")
        self.assertEqual(self.data["lotes"], 3)

    async def test_contract_requests_and_permissions(self):
        self.assertIsNone(await self.handle("Lança hedge com contrato 339/26"))
        self.assertIn("não tem permissão", await self.flow.handle(
            "Lança um hedge sem contrato", has_permission=False,
        ))
        self.flow.save.assert_not_called()
