"""Coleta, confirmação e envio de Hedge sem vínculo com contrato."""

import asyncio
import json
import logging
import math
import re
from decimal import Decimal, InvalidOperation

from app.agents.hedge_tools import HedgeTools
from app.core.config import settings
from app.core.fixacao_api_client import OperationNotSent, OperationRejected, fixacao_api_client


logger = logging.getLogger(__name__)
YES = {"sim", "s", "confirmo", "sim confirmo", "sim, confirmo", "pode enviar"}
NO = {"nao", "n"}
QUANTITIES = {
    "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4,
    "cinco": 5, "seis": 6, "sete": 7, "oito": 8, "nove": 9, "dez": 10,
}
QUANTITY = rf"(?:[0-9]+|{'|'.join(QUANTITIES)})"
SIDE = r"compras?|vendas?"
LEVEL = r"[0-9]+(?:[.,][0-9]+)?"
OPERATIONS = {"venda": "Fix.Venda", "compra": "Fix.Compra", "switch": "Switch"}
SIDE_CODES = {"compra": "C", "venda": "V"}
OPTIONS = dict(zip(("1", "2", "3"), OPERATIONS))
OPERATION_NAME = re.compile(r"\b(?:fix\.?\s*(venda|compra)|(switch))\b")
UNCERTAIN = "O envio está sem resultado conclusivo. Confira o lançamento no Protheus antes de tentar novamente."


class StandaloneHedge(HedgeTools):
    def __init__(self, session_id):
        super().__init__(session_id)
        self.key = f"hedge_sem_contrato:{session_id}"

    @staticmethod
    def is_request(text):
        if re.search(r"\b[0-9]+\s*/\s*[0-9]{2}\s*[a-z]?\b|\b(?:com|do|deste)\s+contrato\b", text):
            return False
        return bool(re.search(r"\bhedge\b", text) and (
            re.search(r"\b(?:lanc[ae]r?|lancamento|faca|fazer|realiz[ae]r?|registr[ae]r?|execut[ae]r?)\b", text)
            or "sem contrato" in text
        ))

    def broker_choice(self, name):
        choice = re.fullmatch(r"(?:opcao\s*)?([0-9]{1,2})", name)
        if choice:
            index = int(choice[1]) - 1
            if 0 <= index < len(self.BROKER_CHOICES):
                return self.BROKER_CHOICES[index]
            return None
        key = re.sub(r"\s+", "", name)
        return self.ACCOUNTS.get("btgpactual" if key == "btg" else key)

    def collect(self, data, text, expected):
        short_operation = None
        if expected == "operation":
            short_operation = re.fullmatch(
                r"(?:(?:operacao\s*[:=]?\s*)?(?:de\s+)?)(compra|venda)", text
            )
        # Fix.Compra e Fix.Venda especificam a operação, não o tipo compra/venda.
        side_text = "" if short_operation else OPERATION_NAME.sub(" ", text)
        sides = {match.rstrip("s") for match in re.findall(rf"\b(?:{SIDE})\b", side_text)}
        if len(sides) == 1:
            data["side"] = sides.pop()
        elif len(sides) > 1:
            data.pop("side", None)

        operations = {fixation or switch for fixation, switch in OPERATION_NAME.findall(text)}
        if short_operation:
            operations.add(short_operation[1])
        option = re.fullmatch(r"(?:opcao\s*)?([123])", text) if expected == "operation" else None
        if option:
            operations.add(OPTIONS[option[1]])
        if len(operations) == 1:
            data["operation"] = operations.pop()
        elif len(operations) > 1:
            data.pop("operation", None)

        count = re.search(
            rf"(?<![\w.,+-])({QUANTITY})\s+(?:lotes?|{SIDE})\b|\blotes?\s*[:=]?\s*({QUANTITY})\b(?![.,][0-9])",
            text,
        )
        quantity = (count[1] or count[2]) if count else None
        if expected == "lotes" and re.fullmatch(QUANTITY, text):
            quantity = text
        if quantity:
            number = QUANTITIES.get(quantity) if quantity in QUANTITIES else int(quantity)
            if number > 0:
                data["lotes"] = number

        broker_text = re.search(r"\b(?:corretora\s+(?:e\s+)?|na\s+|pela\s+|via\s+)([a-z0-9]+(?:\s+(?:fut|otc|pactual))?)\b", text)
        if broker_text or expected == "corret":
            broker = self.broker_choice(broker_text[1] if broker_text else text)
            if broker:
                data["corret"], data["corretDescricao"] = broker
            elif broker_text:
                data.pop("corret", None)

        level = re.search(rf"\b(?:nivel|valor|preco)\s*(?:(?:de|para)\s+|[:=]\s*)?({LEVEL})(?!\w|[.,][0-9])", text)
        level_text = level[1] if level else text if expected == "valor" and re.fullmatch(LEVEL, text) else None
        if level_text:
            try:
                value = Decimal(level_text.replace(",", "."))
                if value > 0 and math.isfinite(float(value)) and float(value) > 0:
                    data["valor"] = str(value)
            except InvalidOperation:
                pass

        if data.get("stage") == "confirm":
            aa = re.search(r"\b(?:(com|sem)\s+aa|(?:lancaa|aa)\s*(?:(?:para|como)\s+|[:=]\s*)?(sim|nao))\b", text)
            if aa:
                data["lancaa"] = "Sim" if (aa[1] or aa[2]) in {"com", "sim"} else "Nao"

        # A operação avulsa não herda vencimento de um contrato.
        months = "|".join(self.MONTHS)
        dated_month = re.search(rf"\b(?:{months})\s*(?:/|-|de\s+)?\s*(?:20)?[0-9]{{2}}\b", text)
        explicit_expiry = re.search(r"\b(?:mes|ano|vencimento)\b", text)
        if expected in {"mesfix", "anofix"} or dated_month or explicit_expiry:
            expiry = {}
            expiry_text = dated_month[0] if dated_month else text
            self.remember_from_text(expiry, f"hedge {expiry_text}", expected=expected)
            data.update({field: expiry[field] for field in ("mesfix", "anofix") if field in expiry})

    def next_question(self, data):
        questions = (
            ("corret", "Informe uma corretora válida.\n" + self.question_for("corret")),
            ("side", "Qual é o tipo do Hedge? Responda Compra ou Venda."),
            ("operation", "Qual é a operação? Responda com o nome ou número.\n"
                     "1 - Fix.Venda\n2 - Fix.Compra\n3 - Switch"),
            ("lotes", self.question_for("lotes")),
            ("valor", "Qual é o nível da operação?"),
            ("mesfix", self.question_for("mesfix")),
            ("anofix", self.question_for("anofix")),
        )
        return next(((field, question) for field, question in questions if field not in data), (None, None))

    def transition(self, previous, updated, *, ttl=3600):
        """Só grava se outro processamento não tiver alterado a sessão."""
        return self._redis().eval(
            """
            local current = redis.call('GET', KEYS[1]) or ''
            if current ~= ARGV[1] then return 0 end
            if ARGV[2] == '' then
                redis.call('DEL', KEYS[1])
            else
                redis.call('SETEX', KEYS[1], ARGV[3], ARGV[2])
            end
            return 1
            """,
            1, self.key,
            json.dumps(previous, ensure_ascii=False) if previous else "",
            json.dumps(updated, ensure_ascii=False) if updated else "",
            ttl,
        )

    async def send_confirmed(self, data):
        code = {
            "venda": "FV",
            "compra": getattr(settings, "cmx_standalone_hedge_buy_code", ""),
            "switch": getattr(settings, "cmx_standalone_hedge_switch_code", ""),
        }[data["operation"]].strip()
        if not code:
            return f"O código Z03 para {OPERATIONS[data['operation']]} precisa ser configurado para enviar esta operação."
        movement = {
            "tipo": SIDE_CODES[data["side"]], "mesfix": data["mesfix"], "anofix": data["anofix"],
            "lotes": data["lotes"], "valor": float(data["valor"]), "operac": code,
            "account": data["corret"], "lancaa": data.get("lancaa", "Nao"),
        }
        sending = {**data, "stage": "sending"}
        if not self.transition(data, sending, ttl=86400):
            return "A proposta mudou ou já está sendo processada. Confira a última resposta do Hedge."
        try:
            result = await asyncio.wait_for(fixacao_api_client.cadastrar_hedge({"movimentos": [movement]}), timeout=60)
        except (OperationNotSent, OperationRejected) as exc:
            self.transition(sending, data)
            return f"{exc}\nRevise o resumo ou confirme novamente para tentar outro envio."
        except asyncio.CancelledError:
            self.transition(sending, {**sending, "stage": "uncertain"}, ttl=86400)
            raise
        except Exception:
            logger.exception("Falha sem resultado conclusivo no Hedge sem contrato")
            self.transition(sending, {**sending, "stage": "uncertain"}, ttl=86400)
            return UNCERTAIN

        if isinstance(result, dict):
            registered = result.get("movimentosRegistrados")
            rejected = result.get("movimentosNaoRegistrados")
            if isinstance(registered, list) and isinstance(rejected, list):
                if len(registered) == 1 and not rejected:
                    self.transition(sending, None)
                    return "Hedge sem contrato registrado no Protheus."
                if not registered and len(rejected) == 1 and isinstance(rejected[0], dict):
                    self.transition(sending, data)
                    reasons = rejected[0].get("motivos") or rejected[0].get("motivo")
                    if isinstance(reasons, list):
                        reasons = "; ".join(map(str, reasons))
                    return f"Hedge sem contrato recusado. {reasons or 'Revise os dados antes de tentar novamente.'}"
        self.transition(sending, {**sending, "stage": "uncertain"}, ttl=86400)
        return UNCERTAIN

    async def handle(self, message, *, has_permission):
        text = self.normalize(message).rstrip(".!?")
        starting = self.is_request(text)
        previous = self.load()
        if not previous and not starting:
            return None
        if not has_permission:
            return "Você não tem permissão para lançar Hedge."
        stage = previous.get("stage")
        if stage == "sending":
            return "O Hedge está sendo enviado. Aguarde o resultado do Protheus."
        if stage == "uncertain":
            return UNCERTAIN
        if text in {"sair", "cancelar"} or (stage == "confirm" and text in NO):
            if self.transition(previous, None):
                return "Hedge sem contrato cancelado."
            return "O Hedge mudou enquanto a mensagem era processada. Confira a última resposta."
        if (stage == "confirm" and text in YES
                and previous.get("side") in SIDE_CODES
                and previous.get("operation") in OPERATIONS):
            return await self.send_confirmed(previous)
        data = {"lancaa": "Nao"} if starting else dict(previous)
        data.setdefault("lancaa", "Nao")
        if data.get("side") not in SIDE_CODES:
            # Propostas antigas podiam guardar Switch no campo que agora é só compra/venda.
            data.pop("side", None)
        expected = data.get("expected")
        self.collect(data, text, expected)
        field, question = self.next_question(data)
        data["expected"] = field
        data["stage"] = "collect" if field else "confirm"
        if not self.transition(previous, data):
            return "O Hedge mudou enquanto a mensagem era processada. Confira a última resposta."
        if question:
            return question
        return (
            "Resumo do Hedge:\n\n"
            "Lançamento sem contrato:\n"
            f"- Tipo: {data['side'].capitalize()}\n"
            f"- Mes Fix: {data['mesfix']}\n"
            f"- Ano Fix: {data['anofix']}\n"
            f"- Lotes: {data['lotes']}\n"
            f"- Nível: {data['valor'].replace('.', ',')}\n"
            f"- Corretora: {data['corretDescricao']}\n"
            f"- Operação: {OPERATIONS[data['operation']]}\n"
            f"- Lanc. AA: {'Sim' if data['lancaa'] == 'Sim' else 'Não'}\n"
            "-----------------------------------------\n"
            "Confirma o envio deste movimento? Responda sim, não ou informe uma correção, como AA para Sim."
        )
