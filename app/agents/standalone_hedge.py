"""Coleta e confirmação de operações de Hedge sem contrato."""

import re
from decimal import Decimal, InvalidOperation

from app.agents.hedge_tools import HedgeTools


YES = {"sim", "s", "confirmo", "sim confirmo", "sim, confirmo", "pode enviar"}
NO = {"nao", "n"}
QUANTITIES = {
    "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4,
    "cinco": 5, "seis": 6, "sete": 7, "oito": 8, "nove": 9, "dez": 10,
}
QUANTITY = rf"(?:[0-9]+|{'|'.join(QUANTITIES)})"
SIDE = r"compras?|vendas?"
LEVEL = r"[0-9]+(?:[.,][0-9]+)?"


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
        sides = {"compra" if match.startswith("compra") else "venda"
                 for match in re.findall(rf"\b(?:{SIDE})\b", text)}
        if len(sides) == 1:
            data["side"] = sides.pop()
        elif len(sides) > 1:
            data.pop("side", None)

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

        level = re.search(rf"\b(?:nivel|valor|preco)\s*(?:(?:de|para)\s+|[:=]\s*)?({LEVEL})(?![\w.,])", text)
        level_text = level[1] if level else text if expected == "valor" and re.fullmatch(LEVEL, text) else None
        if level_text:
            try:
                value = Decimal(level_text.replace(",", "."))
                if value > 0:
                    data["valor"] = str(value)
            except InvalidOperation:
                pass

        ndf = re.search(r"\b(?:(com|sem)\s+ndf|ndf\s*[:=]?\s*(sim|nao))\b", text)
        if ndf:
            data["ndf"] = (ndf[1] or ndf[2]) in {"com", "sim"}
        elif expected == "ndf" and text in YES | NO:
            data["ndf"] = text in YES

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
            ("side", "A operação é de compra ou de venda?"),
            ("lotes", self.question_for("lotes")),
            ("valor", "Qual é o nível da operação?"),
            ("ndf", "A operação precisa de NDF? Responda sim ou não."),
            ("mesfix", self.question_for("mesfix")),
            ("anofix", self.question_for("anofix")),
        )
        return next(((field, question) for field, question in questions if field not in data), (None, None))

    async def handle(self, message, *, has_permission):
        text = self.normalize(message).rstrip(".!?")
        starting = self.is_request(text)
        data = self.load()
        if not data and not starting:
            return None
        if not has_permission:
            return "Você não tem permissão para lançar Hedge."
        if text in {"sair", "cancelar"}:
            self.clear()
            return "Hedge sem contrato cancelado."
        if data.get("stage") == "confirm" and not starting:
            if text in YES:
                return ("Confirmação recebida. O envio de Hedge sem contrato ainda depende "
                        "da configuração da integração com o Protheus.")
            if text in NO:
                self.clear()
                return "Hedge sem contrato cancelado."
        if starting:
            data = {}
        expected = data.get("expected")
        self.collect(data, text, expected)
        field, question = self.next_question(data)
        data["expected"] = field
        data["stage"] = "collect" if field else "confirm"
        self.save(data)
        if question:
            return question
        ndf = "Sim" if data["ndf"] else "Não"
        return (
            "Resumo do Hedge sem contrato\n"
            f"• Corretora: {data['corretDescricao']}\n"
            f"• Operação: {data['side'].capitalize()}\n"
            f"• Lotes: {data['lotes']}\n"
            f"• Nível: {data['valor'].replace('.', ',')}\n"
            f"• NDF: {ndf}\n"
            f"• Vencimento: {data['mesfix']}/{data['anofix']}\n\n"
            "Confirma os dados? Responda sim ou não."
        )
