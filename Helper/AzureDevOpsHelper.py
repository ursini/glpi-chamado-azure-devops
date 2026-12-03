"""Cria o card (Bug) no board do Azure DevOps pela API, com o token (PAT) do analista.

O token precisa só do escopo Work Items: Read & write.
"""
import json
import time
import base64
import logging
import socket
import http.client
import urllib.error
import urllib.request
from urllib.parse import quote

VERSAO = "api-version=7.0"
# board do RPA - Consulta (mudou na daily de 02/12/2026); o config.json pode sobrescrever
ORG_PADRAO = "https://dev.azure.com/dwlaw"
PROJETO_PADRAO = "RPA - Consulta"
TIME_PADRAO = "RPA - Consulta Team"


def _conectar_ipv4(endereco, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, *args, **kwargs):
    """Abre a conexão só por IPv4: pelo IPv6 o dev.azure.com derruba metade das conexões (WinError 10054)."""
    host, porta = endereco
    erro = None
    for *_, destino in socket.getaddrinfo(host, porta, socket.AF_INET, socket.SOCK_STREAM):
        try:
            return socket.create_connection(destino, timeout, source_address)
        except OSError as ex:
            erro = ex
    raise erro or OSError(f"Sem endereço IPv4 para {host}")


class _HTTPSConnectionIPv4(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _conectar_ipv4


class _HTTPSHandlerIPv4(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPSConnectionIPv4, req, context=self._context)


_abridor = urllib.request.build_opener(_HTTPSHandlerIPv4())


class TokenAzureRecusado(Exception):
    pass


class AzureDevOpsHelper:
    def __init__(self, config: dict, token: str):
        self.config = config
        self.base = f"{config.get('url_azure', ORG_PADRAO).rstrip('/')}/{quote(config.get('projeto_azure', PROJETO_PADRAO))}"
        self.auth = "Basic " + base64.b64encode(f":{token}".encode()).decode()

    def _chamar(self, metodo: str, url: str, acao: str, corpo=None, tipo="application/json", tentativas=5):
        """A rede às vezes derruba a conexão com o dev.azure.com no aperto de mão do HTTPS
        (WinError 10054); nesse caso tenta de novo, com uma espera crescente."""
        for tentativa in range(1, tentativas + 1):
            try:
                return self._chamar_uma_vez(metodo, url, acao, corpo, tipo)
            except urllib.error.HTTPError:
                raise
            except (urllib.error.URLError, ConnectionError, TimeoutError) as ex:
                if tentativa == tentativas:
                    raise
                logging.warning(f"AZURE: CONEXÃO FALHOU AO {acao.upper()} (TENTATIVA {tentativa}/{tentativas}): {ex}")
                time.sleep(2 * tentativa)

    def _chamar_uma_vez(self, metodo: str, url: str, acao: str, corpo=None, tipo="application/json"):
        dados = json.dumps(corpo).encode("utf-8") if corpo is not None else None
        req = urllib.request.Request(url, data=dados, method=metodo, headers={"Authorization": self.auth, "Content-Type": tipo})
        try:
            with _abridor.open(req, timeout=60) as resposta:
                texto = resposta.read().decode("utf-8", "ignore")
                # token inválido: o Azure devolve a página de login (HTTP 203, HTML) em vez de 401
                if resposta.status == 203 or "json" not in (resposta.headers.get("Content-Type") or ""):
                    raise TokenAzureRecusado(f"O Azure recusou o token ao {acao}. "
                                             "Confira se ele está certo, não venceu e tem Work Items: Read & write.")
                return json.loads(texto)
        except urllib.error.HTTPError as ex:
            if ex.code in (401, 403):
                raise TokenAzureRecusado(f"O Azure recusou o token ao {acao} (HTTP {ex.code}). "
                                         "Confira se ele não venceu e se tem Work Items: Read & write.")
            detalhe = ex.read().decode("utf-8", "ignore")[:300]
            raise RuntimeError(f"Erro ao {acao} no Azure (HTTP {ex.code}): {detalhe}")

    def sprint_atual(self):
        """Caminho da sprint atual do time (ex.: RPA - Consulta\\SP - DEZ - 2026), ou None se não achar."""
        time = quote(self.config.get("time_azure", TIME_PADRAO))
        dados = self._chamar("GET", f"{self.base}/{time}/_apis/work/teamsettings/iterations?$timeframe=current&{VERSAO}", "buscar a sprint atual")
        valores = dados.get("value") or []
        return valores[0]["path"] if valores else None

    def area_do_time(self):
        """Área padrão do time (a que o board dele mostra). Sem ela o card cai fora do Taskboard.
        "area_azure" no config força uma área fixa; se não achar, usa a raiz do projeto."""
        fixa = (self.config.get("area_azure") or "").strip()
        if fixa:
            return fixa
        try:
            time = quote(self.config.get("time_azure", TIME_PADRAO))
            dados = self._chamar("GET", f"{self.base}/{time}/_apis/work/teamsettings/teamfieldvalues?{VERSAO}", "buscar a área do time")
            if (dados.get("field") or {}).get("referenceName", "System.AreaPath") == "System.AreaPath" and dados.get("defaultValue"):
                return dados["defaultValue"]
        except TokenAzureRecusado:
            raise
        except Exception as ex:
            logging.warning(f"AZURE: NÃO CONSEGUI DESCOBRIR A ÁREA DO TIME, USANDO A DO PROJETO: {ex}")
        return self.config.get("projeto_azure", PROJETO_PADRAO)

    def mover_para_topo(self, id_card: int):
        """Põe o card no topo do backlog do time (e, com isso, no topo do Taskboard), como arrastar na tela.
        Pela API o Azure cria o card sem ordem, e card sem ordem vai para o fim da página."""
        try:
            time = quote(self.config.get("time_azure", TIME_PADRAO))
            backlog = self._chamar("GET", f"{self.base}/{time}/_apis/work/backlogs/Microsoft.RequirementCategory/workItems?api-version=7.0-preview.1",
                                   "buscar a ordem do backlog")
            primeiro = next((w["target"]["id"] for w in backlog.get("workItems") or [] if w["target"]["id"] != id_card), 0)
            self._chamar("PATCH", f"{self.base}/{time}/_apis/work/workitemsorder?{VERSAO}", "mover o card para o topo",
                         {"ids": [id_card], "parentId": 0, "previousId": 0, "nextId": primeiro})
            logging.info(f"AZURE: CARD {id_card} MOVIDO PARA O TOPO DO BOARD")
        except Exception as ex:
            logging.warning(f"AZURE: CARD {id_card} CRIADO, MAS NÃO FOI PARA O TOPO DO BOARD: {ex}")

    def dono_do_token(self):
        """E-mail (ou nome) de quem é o token: é a pessoa rodando o robô, e o card fica no nome dela.
        Devolve None se não conseguir descobrir; aí o card é criado sem responsável."""
        try:
            org = self.config.get("url_azure", ORG_PADRAO).rstrip("/")
            usuario = self._chamar("GET", f"{org}/_apis/connectionData", "descobrir o dono do token").get("authenticatedUser") or {}
            email = ((usuario.get("properties") or {}).get("Account") or {}).get("$value")
            return email or usuario.get("providerDisplayName")
        except Exception as ex:
            logging.warning(f"AZURE: NÃO CONSEGUI DESCOBRIR O DONO DO TOKEN, CARD SAI SEM RESPONSÁVEL: {ex}")
            return None

    def _criar(self, campos: dict) -> dict:
        corpo = [{"op": "add", "path": f"/fields/{nome}", "value": valor} for nome, valor in campos.items()]
        return self._chamar("POST", f"{self.base}/_apis/wit/workitems/$Bug?{VERSAO}", "criar o card", corpo, "application/json-patch+json")

    def criar_bug(self, chamado, sprint) -> int:
        """Cria o Bug no padrão do board e devolve o número do card."""
        campos = {
            "System.Title": chamado.titulo_azure,
            "Microsoft.VSTS.TCM.ReproSteps": chamado.repro_steps_azure,
            "System.Tags": self.config.get("tag_card", "CONS"),
            "System.AreaPath": self.area_do_time(),
            "Microsoft.VSTS.Common.Priority": "2",
            "Microsoft.VSTS.Common.Severity": "3 - Medium",
            # campo obrigatório do Bug no projeto RPA - Consulta: número do chamado no GLPI
            "Custom.GLPI": int(chamado.numero_chamado),
        }
        if sprint:
            campos["System.IterationPath"] = sprint
        # "responsavel_azure" no config força um nome fixo; sem ele, o card vai para o dono do token
        responsavel = (self.config.get("responsavel_azure") or "").strip() or self.dono_do_token()
        if responsavel:
            campos["System.AssignedTo"] = responsavel
        try:
            dados = self._criar(campos)
        except RuntimeError as ex:
            # nome do responsável não reconhecido pelo Azure: cria o card mesmo assim, sem ninguém atribuído
            if not responsavel or "AssignedTo" not in str(ex):
                raise
            logging.warning(f"AZURE: NÃO CONSEGUI ATRIBUIR O CARD A '{responsavel}', CRIANDO SEM RESPONSÁVEL: {ex}")
            del campos["System.AssignedTo"]
            dados = self._criar(campos)
        id_card = int(dados["id"])
        self.mover_para_topo(id_card)
        return id_card
