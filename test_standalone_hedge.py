"""Coleta do Hedge sem contrato com estado em memória."""

from copy import deepcopy
import unittest
from unittest.mock import AsyncMock, Mock, patch

# Reusa as dependências simuladas dos testes de Hedge com contrato.
import test_contract_batch_flow  # noqa: F401
from app.agents.standalone_hedge import StandaloneHedge


class StandaloneHedgeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.flow = StandaloneHedge("teste")
        self.data = {}
        self.flow.load = Mock(side_effect=lambda: deepcopy(self.data))
        self.flow.transition = Mock(side_effect=self.transition)
        send_patch = patch("app.agents.standalone_hedge.fixacao_api_client.cadastrar_hedge", new_callable=AsyncMock)
        self.send = send_patch.start()
        self.addCleanup(send_patch.stop)
        self.send.return_value = {"movimentosRegistrados": [{}], "movimentosNaoRegistrados": []}

    def transition(self, previous, updated, **_):
        if self.data != previous:
            return False
        self.data = deepcopy(updated or {})
        return True

    async def handle(self, message):
        return await self.flow.handle(message, has_permission=True)

    async def test_btg_sale_collects_level_and_expiry(self):
        self.assertIn("1 - Fix.Venda", await self.handle("Aron, lança um hedge de duas vendas na BTG."))
        self.assertIn("nível", await self.handle("1"))
        self.assertIn("mês", await self.handle("215,50"))
        self.assertIn("ano", await self.handle("março"))
        summary = await self.handle("2027")
        for line in ("Resumo do Hedge:", "Lançamento sem contrato:", "Corretora: BTGPactual",
                     "Tipo: Venda", "Operação: Fix.Venda", "Lotes: 2", "Nível: 215,50", "Lanc. AA: Não",
                     "Mes Fix: MAR", "Ano Fix: 2027", "Confirma"):
            self.assertIn(line, summary)
        self.send.assert_not_called()
        self.assertIn("Lanc. AA: Sim", await self.handle("AA para sim"))
        self.send.assert_not_called()
        self.data["ndf"] = True  # Proposta persistida pela versão anterior.
        self.assertIn("registrado", await self.handle("sim"))
        self.send.assert_awaited_once_with({"movimentos": [{
            "tipo": "V", "operac": "FV", "mesfix": "MAR", "anofix": "2027",
            "lotes": 2, "valor": 215.5, "account": "ICE", "lancaa": "Sim",
        }]})

    async def test_unknown_broker_is_requested_and_buy_is_kept(self):
        question = await self.handle("Lançar hedge de 3 compras na Desconhecida")
        self.assertIn("corretora válida", question)
        self.assertIn("corretora válida", await self.handle("BTG errado"))
        self.assertIn("2 - Fix.Compra", await self.handle("BTG Pactual"))
        self.assertEqual(self.data["side"], "compra")
        self.assertEqual(self.data["lotes"], 3)

    async def test_contract_requests_and_permissions(self):
        self.assertIsNone(await self.handle("Lança hedge com contrato 339/26"))
        self.assertIn("não tem permissão", await self.flow.handle(
            "Lança um hedge sem contrato", has_permission=False,
        ))
        self.flow.transition.assert_not_called()

    async def test_operation_number_and_confirmation_send_switch_code(self):
        question = await self.handle("Lança Hedge de 2 compras na BTG, nível 215, março de 2027")
        self.assertIn("1 - Fix.Venda\n2 - Fix.Compra\n3 - Switch", question)
        summary = await self.handle("3")
        self.assertIn("Tipo: Compra", summary)
        self.assertIn("Operação: Switch", summary)
        self.assertIn("registrado", await self.handle("sim"))
        movement = self.send.await_args.args[0]["movimentos"][0]
        self.assertEqual((movement["tipo"], movement["operac"]), ("C", "SW"))

    async def test_fix_purchase_sends_fc_to_z03(self):
        await self.handle("Lança Hedge de uma compra na NDF, nível 111,11, dezembro de 2026")
        summary = await self.handle("compra")
        self.assertIn("Operação: Fix.Compra", summary)
        self.send.assert_not_called()
        self.assertIn("registrado", await self.handle("sim"))
        movement = self.send.await_args.args[0]["movimentos"][0]
        self.assertEqual((movement["tipo"], movement["operac"]), ("C", "FC"))

    async def test_indeterminate_response_blocks_resend(self):
        await self.handle("Lança Hedge de duas vendas na BTG, nível 215, março de 2027")
        await self.handle("Fix.Venda")
        self.send.return_value = {"status_code": 200}
        self.assertIn("sem resultado conclusivo", await self.handle("sim"))
        self.assertIn("sem resultado conclusivo", await self.handle("sim"))
        self.send.assert_awaited_once()

    async def test_legacy_summary_requires_explicit_operation_before_sending(self):
        self.data = {
            "stage": "confirm", "side": "compra", "corret": "NDF", "corretDescricao": "NDF",
            "lotes": 1, "valor": "111.11", "mesfix": "DEZ", "anofix": "2026",
        }
        self.assertIn("2 - Fix.Compra", await self.handle("sim"))
        self.send.assert_not_called()
        summary = await self.handle("Fix.Compra")
        self.assertIn("Tipo: Compra", summary)
        self.assertIn("Operação: Fix.Compra", summary)

    async def test_short_operation_reply_and_next_number_follow_the_current_question(self):
        question = await self.handle("Lance um hedge de compra na NDF")
        self.assertIn("2 - Fix.Compra", question)
        self.assertNotIn("operation", self.data)
        self.assertIn("Quantos lotes", await self.handle("compra"))
        self.assertEqual(self.data["operation"], "compra")
        self.assertIn("nível", await self.handle("2"))
        self.assertEqual((self.data["lotes"], self.data["side"]), (2, "compra"))

        await self.handle("Lance um hedge de compra na NDF")
        self.assertIn("Quantos lotes", await self.handle("operação de venda"))
        self.assertEqual((self.data["side"], self.data["operation"]), ("compra", "venda"))
        self.send.assert_not_called()
