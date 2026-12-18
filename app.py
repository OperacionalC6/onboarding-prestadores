"""
Sistema de Onboarding de Prestadores de Serviço
------------------------------------------------
App Streamlit (arquivo único) que conduz o prestador pelas 7 etapas:

  1. Entrevistas                      (RH)
  2. Formalização e validação de CNPJ (Candidato)
  3. Validação das documentações      (RH)
  4. Assinatura do contrato           (RH)
  5. Provisionamento de acessos       (RH/TI)
  6. Reunião de integração            (RH)
  7. Início das operações             (RH)

Armazenamento:
  * Sem configuração nenhuma, grava em CSV local (data/prestadores.csv).
  * Se existir [gcp_service_account] e [armazenamento] com firestore = true em st.secrets, grava no Firestore
    (um documento por prestador, coleção "prestadores"). Com gcs_bucket, os anexos vão para esse bucket do
    Cloud Storage; sem bucket, ficam no próprio Firestore (coleção "anexos", em partes de até 900 KB).
  * Se existir [gcp_service_account] e sheet_url em st.secrets, grava no Google Sheets.
  * Se existir drive_folder_id, os cartões CNPJ vão para uma pasta do Google Drive.

Validação de CNPJ: BrasilAPI (gratuita) com fallback para publica.cnpj.ws e,
se ambas falharem, declaração manual do candidato marcada para conferência do RH.
"""

import io
import json
import re
import zipfile
import secrets as pysecrets
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import requests
import streamlit as st

# =============================================================================
# CONFIGURAÇÕES GERAIS
# =============================================================================
st.set_page_config(page_title="Onboarding de Prestadores", page_icon="🤝", layout="wide")

CNAE_EXIGIDO = "7319002"  # 7319-0/02 Promoção de vendas
VAGAS = ["Operador EGV", "Corretor EGV", "Líder de EGV", "Gerente de Negócios", "Gerente Comercial"]
VAGAS_RENOMEADAS = {"Gestor Comercial": "Gerente Comercial"}  # nome antigo -> atual, para registros já gravados
VAGAS_ACEITAM_MEI = {"Operador EGV", "Corretor EGV", "Líder de EGV"}  # nas demais vagas o CNPJ não pode ser MEI
STATUS_ENTREVISTA = ["Em Triagem", "Em Entrevista", "Aprovado", "Banco de Espera", "Sem Resposta", "Reprovado", "Candidato Desistiu"]
STATUS_ENCERRADOS = ("Reprovado", "Candidato Desistiu", "Sem Resposta")  # processo encerrado; ficam ocultos no quadro por padrão
STATUS_TRIAGEM = ("Em Triagem",) + STATUS_ENCERRADOS  # ficam na coluna Triagem; Banco de Espera fica em Entrevista
UFS = ["", "AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG", "PA", "PB", "PR",
       "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC", "SP", "SE", "TO"]
ESTADOS_CIVIS = ["Solteiro(a)", "Casado(a)", "União estável", "Divorciado(a)", "Viúvo(a)"]
STATUS_ATIVO = "Ativo / Operação Iniciada"
DOC_APROVADA = "Aprovada"
DOC_APROVADA_PEND = "Aprovada (CNPJ pendente)"
DOCS_LIBERADAS = (DOC_APROVADA, DOC_APROVADA_PEND)
SIM = "Sim"
NA = "N/A"  # item que não se aplica ao prestador (não elegível); conta como resolvido


def resolvido(v):
    return v in (SIM, NA)

DATA_DIR = Path(__file__).parent / "data"
CSV_PATH = DATA_DIR / "prestadores.csv"
UPLOAD_DIR = DATA_DIR / "uploads"

COLUNAS = [
    "id", "codigo_acesso", "criado_em", "atualizado_em",
    # Etapa 1
    "nome", "email", "email_corporativo", "telefone", "telefone_corporativo", "vaga", "regiao_cidade", "regiao_uf",
    "status_entrevista", "obs_entrevista", "curriculo",
    "avaliacao_nota", "avaliacao_resumo", "avaliacao",
    # Etapa 3 (formulário do candidato: dados e CNPJ)
    "nome_completo", "cpf", "rg", "data_nascimento", "endereco", "estado_civil",
    "cep", "uf", "cidade", "bairro", "logradouro", "numero", "complemento",
    "possui_cnpj", "cnpj", "razao_social", "natureza_juridica", "situacao_cnpj",
    "is_mei", "regime_tributario", "tem_cnae", "cnae_principal", "cnaes_secundarios", "fonte_validacao",
    "cnpj_apto", "cartao_cnpj", "doc_identidade", "comprovante_residencia", "form_enviado_em",
    # Etapa 2 (validação de documentos)
    "doc_status", "doc_obs", "doc_validado_em", "tj_check", "tj_arquivo", "tj_conferido_em", "tj_email_em",
    "ac_check", "ac_arquivo", "ac_conferido_em",
    # Etapa 4
    "contrato_enviado", "contrato_assinado", "contrato_data", "contrato_arquivo",
    # Etapa 5
    "ti_email", "ti_looker", "ti_propostas", "ti_email_usuario", "ti_looker_usuario", "ti_propostas_usuario",
    "mat_computador", "mat_celular", "mat_uniforme",
    # Etapa 6
    "onb_material", "onb_metas", "onb_cultura", "data_integracao", "padrinho",
    # Etapa 7
    "status_final", "operacao_iniciada_em",
    # Anexos avulsos do RH (lista JSON: descricao, valor, em)
    "outros_anexos",
    # Dados bancários do prestador (para pagamento)
    "banco", "agencia", "conta", "chave_pix",
]

ETAPAS = {
    1: "1. Entrevistas",
    2: "2. Validação de documentos",
    3: "3. Formalização / CNPJ",
    4: "4. Assinatura do contrato",
    5: "5. Acessos (TI)",
    6: "6. Integração / Onboarding",
    7: "7. Início das operações",
}


def secret(chave, padrao=None):
    """Lê st.secrets sem quebrar quando não existe secrets.toml."""
    try:
        return st.secrets[chave]
    except Exception:
        return padrao


def hora_brasilia():
    """Hora de São Paulo. O servidor do Streamlit roda em UTC, 3 horas à frente."""
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Sao_Paulo")).replace(tzinfo=None)


def agora():
    return hora_brasilia().strftime("%Y-%m-%d %H:%M")


def data_inicio_br(v):
    """Data de início da operação em dd/mm/aaaa (registros antigos guardavam também a hora)."""
    try:
        return date.fromisoformat(str(v)[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return v


def data_br(txt):
    try:
        return datetime.strptime(txt, "%Y-%m-%d %H:%M").strftime("%d/%m/%Y às %H:%M")
    except ValueError:
        return txt


def so_digitos(txt):
    return re.sub(r"\D", "", txt or "")


def fmt_cnae(c):
    c = so_digitos(c).zfill(7)
    return f"{c[:4]}-{c[4]}/{c[5:]}"


def fmt_cnpj(c):
    c = so_digitos(c)
    if len(c) != 14:
        return c
    return f"{c[:2]}.{c[2:5]}.{c[5:8]}/{c[8:12]}-{c[12:]}"


# =============================================================================
# ARMAZENAMENTO (CSV local, Firestore ou Google Sheets, troca transparente)
# =============================================================================
def cfg_gcp(chave, padrao=None):
    """Configuração da seção [armazenamento] dos secrets."""
    try:
        return (secret("armazenamento") or {}).get(chave, padrao)
    except Exception:
        return padrao


def usa_firestore():
    return bool(secret("gcp_service_account")) and bool(cfg_gcp("firestore"))


def usa_gcs():
    return bool(secret("gcp_service_account")) and bool(cfg_gcp("gcs_bucket"))


def nuvem():
    """Onde os anexos ficam: "gcs" (bucket), "fs" (Firestore, sem precisar de cartão) ou None (disco/Drive)."""
    return "gcs" if usa_gcs() else "fs" if usa_firestore() else None


def usa_sheets():
    return not usa_firestore() and bool(secret("gcp_service_account")) and bool(secret("sheet_url"))


def nome_armazenamento():
    banco = ("Firestore (GCP)" if usa_firestore() else "Google Sheets" if usa_sheets() else "CSV local (demonstração)")
    anexos = {"gcs": "Cloud Storage", "fs": "Firestore"}.get(nuvem()) or (
        "Google Drive" if secret("drive_folder_id") else "disco local")
    return f"Dados: {banco} · Anexos: {anexos}"


@st.cache_resource(show_spinner=False)
def _sessao_gcp():
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.service_account import Credentials

    creds = Credentials.from_service_account_info(dict(secret("gcp_service_account")),
                                                  scopes=["https://www.googleapis.com/auth/cloud-platform"])
    return AuthorizedSession(creds)


def _url_firestore(doc="", colecao=None):
    projeto = cfg_gcp("projeto") or dict(secret("gcp_service_account"))["project_id"]
    base = f"https://firestore.googleapis.com/v1/projects/{projeto}/databases/(default)/documents/"
    return base + (colecao or cfg_gcp("colecao", "prestadores")) + (f"/{doc}" if doc else "")


@st.cache_data(ttl=60, show_spinner=False)
def _ler_firestore():
    linhas, token = [], None
    while True:
        params = {"pageSize": 300, **({"pageToken": token} if token else {})}
        r = _sessao_gcp().get(_url_firestore(), params=params, timeout=30)
        r.raise_for_status()
        dados = r.json()
        for d in dados.get("documents", []):
            linhas.append({k: v.get("stringValue", "") for k, v in d.get("fields", {}).items()})
        token = dados.get("nextPageToken")
        if not token:
            break
    return pd.DataFrame(linhas, columns=COLUNAS) if linhas else pd.DataFrame(columns=COLUNAS)


def _gravar_firestore(linha):
    corpo = {"fields": {c: {"stringValue": str(linha.get(c, "") or "")} for c in COLUNAS}}
    r = _sessao_gcp().patch(_url_firestore(linha["id"]), json=corpo, timeout=30)
    r.raise_for_status()
    _ler_firestore.clear()


@st.cache_resource(show_spinner=False)
def _worksheet():
    import gspread

    gc = gspread.service_account_from_dict(dict(secret("gcp_service_account")))
    sh = gc.open_by_url(secret("sheet_url"))
    nome_aba = secret("sheet_tab", "prestadores")
    try:
        ws = sh.worksheet(nome_aba)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=nome_aba, rows=1000, cols=len(COLUNAS))
    return ws


@st.cache_data(ttl=20, show_spinner=False)
def _ler_sheets():
    valores = _worksheet().get_all_values()
    if not valores:
        return pd.DataFrame(columns=COLUNAS)
    return pd.DataFrame(valores[1:], columns=valores[0])


def carregar():
    if usa_firestore():
        df = _ler_firestore().copy()
    elif usa_sheets():
        df = _ler_sheets().copy()
    elif CSV_PATH.exists():
        df = pd.read_csv(CSV_PATH, dtype=str, keep_default_na=False)
    else:
        df = pd.DataFrame(columns=COLUNAS)
    for c in COLUNAS:
        if c not in df.columns:
            df[c] = ""
    df = df[COLUNAS].fillna("").astype(str)
    df["vaga"] = df["vaga"].replace(VAGAS_RENOMEADAS)
    return df


def salvar(df):
    df = df[COLUNAS].fillna("").astype(str)
    if usa_sheets():
        ws = _worksheet()
        ws.clear()
        ws.update(range_name="A1", values=[COLUNAS] + df.values.tolist())
        _ler_sheets.clear()
    else:
        DATA_DIR.mkdir(exist_ok=True)
        df.to_csv(CSV_PATH, index=False)


def buscar(pid):
    df = carregar()
    linha = df[df["id"] == pid]
    return None if linha.empty else linha.iloc[0].to_dict()


def atualizar(pid, **campos):
    df = carregar()
    idx = df.index[df["id"] == pid]
    if len(idx) == 0:
        st.error("Registro não encontrado.")
        return
    antes = df.loc[idx[0]].to_dict()
    for k, v in campos.items():
        df.loc[idx, k] = "" if v is None else str(v)
    df.loc[idx, "atualizado_em"] = agora()
    depois = df.loc[idx[0]].to_dict()
    if usa_firestore():  # grava só o documento do prestador
        _gravar_firestore(depois)
    else:
        salvar(df)
    notificar_mudanca_etapa(antes, depois)


CAMPOS_ANEXO = ("curriculo", "avaliacao", "doc_identidade", "comprovante_residencia", "cartao_cnpj", "tj_arquivo", "ac_arquivo",
                "contrato_arquivo")


def excluir(pid):
    """Apaga o prestador e os anexos dele."""
    df = carregar()
    linha = df[df["id"] == pid]
    if linha.empty:
        return
    for campo in CAMPOS_ANEXO:
        apagar_anexo(linha.iloc[0][campo])
    for extra in outros_anexos(linha.iloc[0]):
        apagar_anexo(extra["valor"])
    if usa_firestore():
        _sessao_gcp().delete(_url_firestore(pid), timeout=30).raise_for_status()
        _ler_firestore.clear()
    else:
        salvar(df[df["id"] != pid])


def apagar_anexo(valor):
    try:
        if valor.startswith(("gcs:", "fs:")):
            apagar_nuvem(valor.split(":", 1)[1])
        elif valor.startswith("local:"):
            (UPLOAD_DIR / valor[6:]).unlink(missing_ok=True)
    except Exception:
        pass  # anexo que não existe mais não impede a exclusão


# =============================================================================
# E-MAIL COM O RESUMO A CADA MUDANÇA DE ETAPA (Gmail com senha de app)
# =============================================================================
DESTINATARIOS_PADRAO = ["financeirolancefinanciamentos@gmail.com", "operacionalc6ehs@gmail.com"]
COPIA_PADRAO = ["comercial@lancefinanciamentos.com.br"]  # em cópia em todos os e-mails
COPIA_TJ_PADRAO = ["tatilima33@hotmail.com"]  # só no e-mail de entrada na validação, para o check no TJ


def cfg_email(chave, padrao=None):
    try:
        return (secret("email") or {}).get(chave, padrao)
    except Exception:
        return padrao


def usa_email():
    return bool(cfg_email("remetente")) and bool(cfg_email("senha_app"))


def notificar_mudanca_etapa(antes, depois):
    """Envia o one page por e-mail quando alguma etapa muda de situação (ex.: não iniciada → concluída)."""
    if not usa_email():
        return
    st_antes, st_depois = status_etapas(antes), status_etapas(depois)
    mudancas = [f"{nome}: {CORES_STATUS[a][3]} → {CORES_STATUS[d][0]} {CORES_STATUS[d][3]}"
                for nome, a, d in zip(ABAS_FICHA, st_antes, st_depois) if a != d]
    if not mudancas:
        return
    # O candidato acabou de enviar os dados: a Tatiana recebe junto para fazer o check de processos no TJ.
    check_tj = not antes["form_enviado_em"] and bool(depois["form_enviado_em"])
    try:
        enviar_resumo(depois, mudancas, check_tj)
        st.session_state["_email_ok"] = True
        if check_tj:
            _marcar_email_tj(depois["id"])
    except Exception as e:
        st.session_state["_email_erro"] = str(e)


def _marcar_email_tj(pid):
    """Registra quando o e-mail do check do TJ saiu, sem disparar outra notificação."""
    df = carregar()
    i = df.index[df["id"] == pid]
    if len(i) == 0:
        return
    df.loc[i, "tj_email_em"] = agora()
    if usa_firestore():
        _gravar_firestore(df.loc[i[0]].to_dict())
    else:
        salvar(df)


def dados_check_tj(r):
    """Quadro do topo do e-mail da Tatiana e do Comercial. Nome da Carteira fica em branco para eles preencherem."""
    return {
        "Nome da Carteira": "",
        "Nome completo": r["nome_completo"] or r["nome"],
        "CPF": fmt_cpf(r["cpf"]),
        "E-mail": r["email"],
        "Celular c/ DDD": fmt_tel(r["telefone"]),
        "Primeiro acesso à plataforma": "Sim",
        "Já foi vendedor / lojista": "Não",
    }


LIMITE_ANEXOS_EMAIL = 20 * 1024 * 1024  # o Gmail recusa mensagens acima de 25 MB


def anexar_documentos_tj(msg, r):
    """Anexa ao e-mail do check do TJ a CNH/RG com CPF e o Cartão CNPJ que o candidato enviou."""
    import mimetypes

    total = 0
    for campo, rotulo in (("doc_identidade", "CNH ou RG com CPF"), ("cartao_cnpj", "Cartão CNPJ")):
        arq = ler_arquivo(r[campo]) if r[campo] else None
        if not arq or total + len(arq[1]) > LIMITE_ANEXOS_EMAIL:
            continue
        total += len(arq[1])
        nome = nome_anexo(r, r[campo])
        tipo = (mimetypes.guess_type(nome)[0] or "application/octet-stream").split("/")
        msg.add_attachment(arq[1], maintype=tipo[0], subtype=tipo[1], filename=f"{rotulo} - {nome}")


def enviar_resumo(r, mudancas, check_tj=False):
    import smtplib
    from email.message import EmailMessage

    destinos = list(cfg_email("destinatarios", DESTINATARIOS_PADRAO))
    copia = list(cfg_email("copia", COPIA_PADRAO)) + (list(cfg_email("copia_tj", COPIA_TJ_PADRAO)) if check_tj else [])
    msg = EmailMessage()
    etapa = mudancas[0].split(":")[0] + (f" (+{len(mudancas) - 1})" if len(mudancas) > 1 else "")
    msg["Subject"] = (f"Onboarding · {r['nome']} · dados para check de processos no TJ" if check_tj
                      else f"Onboarding · {r['nome']} · {etapa} atualizada")
    msg["From"] = f"Onboarding de Prestadores <{cfg_email('remetente')}>"
    msg["To"] = ", ".join(destinos)
    if copia:
        msg["Cc"] = ", ".join(copia)
    texto = "O que mudou:\n" + "\n".join(f"- {m}" for m in mudancas)
    bloco_tj = ""
    if check_tj:
        dados = dados_check_tj(r)
        texto = ("Check de processos no TJ\nO candidato enviou os dados. Tatiana, por favor faça a consulta de "
                 "ações judiciais e devolva o PDF ao RH para anexar na ficha.\n\n"
                 + "\n".join(f"{k}: {v}" for k, v in dados.items())
                 + "\n\n" + texto)
        linhas = "".join(f'<tr><td style="padding:3px 12px 3px 0;color:#6B7280;">{esc(k)}</td>'
                         + (f"<td style=\"padding:3px 0;\"><b>{esc(v)}</b></td></tr>" if v else  # campo para preencher
                          '<td style="padding:3px 0;"><span style="display:inline-block;width:220px;'
                          'border-bottom:1px solid #9CA3AF;">&nbsp;</span></td></tr>') for k, v in dados.items())
        bloco_tj = ('<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#111827;max-width:720px;'
                    'margin:0 auto 12px;padding:12px 14px;border:1px solid #FCD34D;background:#FFFBEB;border-radius:8px;">'
                    "<b>⚖️ Check de processos no TJ</b><br>O candidato enviou os dados. Tatiana, por favor faça a "
                    "consulta de ações judiciais e devolva o PDF ao RH para anexar na ficha."
                    f'<table style="margin-top:8px;border-collapse:collapse;">{linhas}</table></div>')
    msg.set_content(texto + "\n\nAbra este e-mail em um leitor com HTML para ver o resumo completo.")
    lista = "".join(f"<li>{esc(m)}</li>" for m in mudancas)
    msg.add_alternative(
        bloco_tj +
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#111827;max-width:720px;'
        f'margin:0 auto 12px;"><b>O que mudou agora:</b><ul style="margin:6px 0 0;">{lista}</ul></div>'
        + onepage_html(r), subtype="html")
    if check_tj:
        anexar_documentos_tj(msg, r)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
        smtp.login(cfg_email("remetente"), str(cfg_email("senha_app")).replace(" ", ""))
        smtp.send_message(msg)


def fmt_regiao(r):
    """Região de atuação: Cidade/UF (vazio se não preenchida)."""
    cid, uf = str(r.get("regiao_cidade", "") or "").strip(), str(r.get("regiao_uf", "") or "").strip()
    return f"{cid}/{uf}" if cid and uf else cid or uf


def criar(nome, email, telefone, vaga, status, regiao_cidade="", regiao_uf=""):
    df = carregar()
    novo = {c: "" for c in COLUNAS}
    novo.update(
        id=pysecrets.token_hex(4),
        codigo_acesso=pysecrets.token_hex(3).upper(),
        criado_em=agora(), atualizado_em=agora(),
        nome=nome.strip(), email=email.strip().lower(), telefone=telefone.strip(),
        vaga=vaga.strip(), status_entrevista=status,
        regiao_cidade=titulo_nome(regiao_cidade) if regiao_cidade.strip() else "", regiao_uf=regiao_uf,
    )
    if usa_firestore():
        _gravar_firestore(novo)
        return novo
    df = pd.concat([df, pd.DataFrame([novo])], ignore_index=True)
    salvar(df)
    return novo


def guardar_arquivo(pid, arquivo):
    """Salva um anexo (cartão CNPJ, currículo, contrato) no Google Drive (se configurado) ou em disco local."""
    nome = f"{pid}_{re.sub(r'[^A-Za-z0-9._-]', '_', arquivo.name)}"
    conteudo = arquivo.getvalue()
    if nuvem():
        try:
            gravar_nuvem(nome, conteudo, arquivo.type)
            return f"{nuvem()}:{nome}"
        except Exception as e:
            st.warning(f"Não foi possível guardar o anexo na nuvem ({e}). Arquivo salvo localmente.")
    pasta = secret("drive_folder_id")
    if pasta and secret("gcp_service_account"):
        try:
            from google.auth.transport.requests import AuthorizedSession
            from google.oauth2.service_account import Credentials

            creds = Credentials.from_service_account_info(
                dict(secret("gcp_service_account")),
                scopes=["https://www.googleapis.com/auth/drive"],
            )
            meta = json.dumps({"name": nome, "parents": [pasta]})
            limite = "onboarding_boundary"
            corpo = (
                f"--{limite}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
                f"--{limite}\r\nContent-Type: {arquivo.type or 'application/octet-stream'}\r\n\r\n"
            ).encode() + conteudo + f"\r\n--{limite}--".encode()
            r = AuthorizedSession(creds).post(
                "https://www.googleapis.com/upload/drive/v3/files"
                "?uploadType=multipart&supportsAllDrives=true&fields=id,webViewLink",
                data=corpo,
                headers={"Content-Type": f"multipart/related; boundary={limite}"},
                timeout=60,
            )
            r.raise_for_status()
            return r.json()["webViewLink"]
        except Exception as e:  # cai para o disco local
            st.warning(f"Não foi possível enviar ao Google Drive ({e}). Arquivo salvo localmente.")
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    (UPLOAD_DIR / nome).write_bytes(conteudo)
    return f"local:{nome}"


def _url_gcs(nome="", upload=False):
    from urllib.parse import quote

    base = "https://storage.googleapis.com/" + ("upload/" if upload else "") + f"storage/v1/b/{cfg_gcp('gcs_bucket')}/o"
    return base if upload or not nome else f"{base}/{quote('anexos/' + nome, safe='')}"


PARTE_FS = 900_000  # bytes por documento (o Firestore aceita até 1 MiB)


def _parte_fs(nome, i):
    return nome if i == 0 else f"{nome}__p{i}"


def gravar_nuvem(nome, conteudo, tipo=None):
    if nuvem() == "gcs":
        r = _sessao_gcp().post(_url_gcs(upload=True), params={"uploadType": "media", "name": "anexos/" + nome},
                               data=conteudo, headers={"Content-Type": tipo or "application/octet-stream"},
                               timeout=120)
        r.raise_for_status()
        return
    import base64

    partes = [conteudo[i:i + PARTE_FS] for i in range(0, len(conteudo), PARTE_FS)] or [b""]
    for i, pedaco in enumerate(partes):
        campos = {"dados": {"bytesValue": base64.b64encode(pedaco).decode()}}
        if i == 0:
            campos.update(nome={"stringValue": nome}, tipo={"stringValue": tipo or ""},
                          partes={"integerValue": str(len(partes))})
        r = _sessao_gcp().patch(_url_firestore(_parte_fs(nome, i), "anexos"), json={"fields": campos}, timeout=60)
        r.raise_for_status()


def listar_nuvem(prefixo):
    if nuvem() == "gcs":
        r = _sessao_gcp().get(_url_gcs(), params={"prefix": "anexos/" + prefixo}, timeout=30)
        r.raise_for_status()
        return sorted(o["name"][len("anexos/"):] for o in r.json().get("items", []))
    nomes, token = [], None
    while True:
        params = {"pageSize": 300, "mask.fieldPaths": "nome", **({"pageToken": token} if token else {})}
        r = _sessao_gcp().get(_url_firestore(colecao="anexos"), params=params, timeout=30)
        r.raise_for_status()
        dados = r.json()
        nomes += [d["name"].rsplit("/", 1)[1] for d in dados.get("documents", [])]
        token = dados.get("nextPageToken")
        if not token:
            break
    return sorted(n for n in nomes if n.startswith(prefixo) and "__p" not in n)


def apagar_nuvem(nome):
    if nuvem() == "gcs":
        _sessao_gcp().delete(_url_gcs(nome), timeout=30)
        return
    r = _sessao_gcp().get(_url_firestore(nome, "anexos"), params={"mask.fieldPaths": "partes"}, timeout=30)
    total = int(r.json().get("fields", {}).get("partes", {}).get("integerValue", 1)) if r.ok else 1
    for i in range(total):
        _sessao_gcp().delete(_url_firestore(_parte_fs(nome, i), "anexos"), timeout=30)


def _ler_fs(nome):
    import base64

    pedacos, total, i = [], 1, 0
    while i < total:
        r = _sessao_gcp().get(_url_firestore(_parte_fs(nome, i), "anexos"), timeout=60)
        if not r.ok:
            return None
        campos = r.json().get("fields", {})
        if i == 0:
            total = int(campos.get("partes", {}).get("integerValue", 1))
        pedacos.append(base64.b64decode(campos.get("dados", {}).get("bytesValue", "")))
        i += 1
    return b"".join(pedacos)


def ler_arquivo(valor):
    """Conteúdo de um anexo gravado (gcs:, fs: ou local:) como (nome, bytes), ou None se não estiver disponível."""
    try:
        if valor.startswith("gcs:"):
            r = _sessao_gcp().get(_url_gcs(valor[4:]), params={"alt": "media"}, timeout=60)
            return (valor[4:], r.content) if r.ok else None
        if valor.startswith("fs:"):
            conteudo = _ler_fs(valor[3:])
            return (valor[3:], conteudo) if conteudo is not None else None
        if valor.startswith("local:"):
            caminho = UPLOAD_DIR / valor[6:]
            return (caminho.name, caminho.read_bytes()) if caminho.exists() else None
    except Exception:
        return None
    return None


# =============================================================================
# VALIDAÇÕES (CPF, CNPJ, MEI, CNAE)
# =============================================================================
def cpf_valido(cpf):
    c = so_digitos(cpf)
    if len(c) != 11 or len(set(c)) == 1:
        return False
    for i in (9, 10):
        soma = sum(int(c[j]) * (i + 1 - j) for j in range(i))
        if (soma * 10 % 11) % 10 != int(c[i]):
            return False
    return True


def fmt_cpf(c):
    c = so_digitos(c)
    return f"{c[:3]}.{c[3:6]}.{c[6:9]}-{c[9:]}" if len(c) == 11 else c


def tel_digitos(t):
    d = so_digitos(t)
    if len(d) in (12, 13) and d.startswith("55"):  # +55 informado
        d = d[2:]
    return d.lstrip("0") if len(d) in (11, 12) and d.startswith("0") else d


def fmt_tel(t):
    d = tel_digitos(t)
    if len(d) == 11:
        return f"({d[:2]}) {d[2:7]}-{d[7:]}"
    if len(d) == 10:
        return f"({d[:2]}) {d[2:6]}-{d[6:]}"
    return t


# Cada validador devolve "" quando o valor está certo ou a mensagem de erro.
def erro_obrigatorio(v):
    return "" if str(v).strip() else "Campo obrigatório."


def erro_nome(v, completo=True):
    v = " ".join(str(v).split())
    if not v:
        return "Campo obrigatório."
    if not re.fullmatch(r"[A-Za-zÀ-ÿ' .-]+", v):
        return "Use apenas letras."
    if completo and len([p for p in v.split(" ") if len(p) > 1]) < 2:
        return "Informe nome e sobrenome."
    return "" if len(v) >= 3 else "Nome muito curto."


def erro_email(v):
    v = str(v).strip()
    if not v:
        return "Campo obrigatório."
    ok = re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}", v)
    return "" if ok else "E-mail inválido. Exemplo: nome@empresa.com.br"


def erro_tel_corporativo(v):
    """Telefone corporativo é opcional e pode ser fixo; só confere o DDD e a quantidade de dígitos."""
    d = tel_digitos(v)
    if not d:
        return ""
    return "" if len(d) in (10, 11) and d[0] != "0" else "Informe o telefone com DDD: (99) 99999-9999."


def erro_tel(v):
    if not str(v).strip():
        return "Campo obrigatório."
    d = tel_digitos(v)
    if len(d) != 11:
        return "Informe o celular com DDD: (99) 99999-9999."
    if d[0] == "0" or d[1] == "0":
        return "DDD inválido."
    if d[2] != "9":
        return "Celular deve começar com 9 depois do DDD."
    return ""


def erro_cpf(v):
    if not str(v).strip():
        return "Campo obrigatório."
    return "" if cpf_valido(v) else "CPF inválido. Confira os números."


def erro_rg(v):
    d = re.sub(r"[^0-9A-Za-z]", "", str(v))
    if not d:
        return "Campo obrigatório."
    return "" if 4 <= len(d) <= 14 and any(ch.isdigit() for ch in d) else "RG inválido."


def erro_cep(v):
    if not str(v).strip():
        return "Campo obrigatório."
    return "" if len(so_digitos(v)) == 8 else "CEP com 8 números: 00000-000."


def erro_numero(v):
    v = str(v).strip()
    if not v:
        return "Campo obrigatório. Use S/N se não houver."
    return "" if re.fullmatch(r"(?i)\d{1,6}[A-Za-z]?|s/?n", v) else "Use só números (ex.: 120 ou 120A) ou S/N."


def erro_texto(v, minimo=2):
    v = str(v).strip()
    if not v:
        return "Campo obrigatório."
    return "" if len(v) >= minimo else "Muito curto."


def erro_nascimento(d):
    hoje = date.today()
    idade = hoje.year - d.year - ((hoje.month, hoje.day) < (d.month, d.day))
    return "" if 18 <= idade <= 90 else "O prestador precisa ter 18 anos ou mais."


def erro_usuario(v):
    v = str(v).strip()
    if not v:
        return "Campo obrigatório."
    return "" if " " not in v else "Usuário não pode ter espaços."


def titulo_nome(v):
    """'maria  DA silva' -> 'Maria da Silva'."""
    minusc = {"da", "de", "do", "das", "dos", "e"}
    partes = " ".join(str(v).split()).lower().split(" ")
    return " ".join(p if i and p in minusc else p.capitalize() for i, p in enumerate(partes))


def formatar(chave, funcao):
    """Callback de on_change: reformata o valor digitado (ex.: telefone vira (31) 99999-9999)."""
    def _f():
        st.session_state[chave] = funcao(st.session_state.get(chave, ""))
    return _f


# Bandeira em SVG: o Windows não desenha emojis de bandeira (mostra "BR").
BANDEIRA_BR = ('<svg width="28" height="20" viewBox="0 0 28 20" aria-label="Brasil">'
               '<rect width="28" height="20" rx="2" fill="#009C3B"/>'
               '<polygon points="14,2.5 25.5,10 14,17.5 2.5,10" fill="#FFDF00"/>'
               '<circle cx="14" cy="10" r="4.6" fill="#002776"/></svg>')


def campo_celular(col, chave, erro=None):
    """Celular com bandeira do Brasil e máscara (99) 99999-9999."""
    with col:
        html('<div class="cel-rotulo">Celular (WhatsApp) *</div><div class="cel-ajuda">Para contato via WhatsApp</div>')
        a, b = st.container(key=f"celwrap_{chave}").columns([1, 5], gap="small", vertical_alignment="center")
        a.markdown(f'<div class="cel-ddi" title="Brasil (+55)">{BANDEIRA_BR}</div>', unsafe_allow_html=True)
        valor = b.text_input("Celular (WhatsApp)", key=chave, placeholder="(99) 99999-9999",
                             label_visibility="collapsed", on_change=formatar(chave, fmt_tel))
        mostrar_erro(col, erro)
    return valor


def mostrar_erro(col, msg):
    if msg:
        col.markdown(f'<div class="erro-campo">⚠️ {esc(msg)}</div>', unsafe_allow_html=True)


def cnpj_valido(cnpj):
    c = so_digitos(cnpj)
    if len(c) != 14 or len(set(c)) == 1:
        return False

    def dv(base, pesos):
        resto = sum(int(a) * b for a, b in zip(base, pesos)) % 11
        return "0" if resto < 2 else str(11 - resto)

    p1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    return c[12] == dv(c[:12], p1) and c[13] == dv(c[:13], [6] + p1)


def _parse_brasilapi(d):
    secundarios = [str(x.get("codigo") or "") for x in (d.get("cnaes_secundarios") or [])]
    return {
        "razao_social": d.get("razao_social", ""),
        "natureza_juridica": d.get("natureza_juridica", ""),
        "situacao": (d.get("descricao_situacao_cadastral") or "").upper(),
        "is_mei": bool(d.get("opcao_pelo_mei")) and not d.get("data_exclusao_do_mei"),
        "cnae_principal": str(d.get("cnae_fiscal") or ""),
        "cnaes_secundarios": [s for s in secundarios if s and s != "0"],
        "fonte": "BrasilAPI",
    }


def _parse_cnpjws(d):
    est = d.get("estabelecimento") or {}
    simples = d.get("simples") or {}
    return {
        "razao_social": d.get("razao_social", ""),
        "natureza_juridica": (d.get("natureza_juridica") or {}).get("descricao", ""),
        "situacao": (est.get("situacao_cadastral") or "").upper(),
        "is_mei": (simples.get("mei") or "").lower() == "sim",
        "cnae_principal": str((est.get("atividade_principal") or {}).get("id") or ""),
        "cnaes_secundarios": [str(x.get("id")) for x in (est.get("atividades_secundarias") or [])],
        "fonte": "CNPJ.ws",
    }


def _parse_receitaws(d):
    if d.get("status") == "ERROR":
        raise LookupError(d.get("message", ""))
    simei = d.get("simei") or {}
    principais = [so_digitos(x.get("code", "")) for x in (d.get("atividade_principal") or [])]
    secundarios = [so_digitos(x.get("code", "")) for x in (d.get("atividades_secundarias") or [])]
    return {
        "razao_social": d.get("nome", ""),
        "natureza_juridica": d.get("natureza_juridica", ""),
        "situacao": (d.get("situacao") or "").upper(),
        # O ReceitaWS gratuito nem sempre informa o SIMEI; sem essa informação o candidato declara.
        "is_mei": simei.get("optante") if "optante" in simei else None,
        "cnae_principal": principais[0] if principais else "",
        "cnaes_secundarios": [x for x in principais[1:] + secundarios if x and set(x) != {"0"}],
        "fonte": "ReceitaWS",
    }


@st.cache_data(ttl=600, show_spinner=False)
def consultar_cnpj(cnpj):
    """Retorna dict com status: ok | nao_encontrado | indisponivel.

    BrasilAPI e CNPJ.ws usam a base pública da Receita, atualizada cerca de uma vez por mês:
    CNPJs abertos há poucas semanas ainda não aparecem nelas. O ReceitaWS consulta a Receita
    de forma mais direta e costuma achar CNPJs novos (limite gratuito de 3 consultas/minuto).
    """
    c = so_digitos(cnpj)
    fontes = [
        (f"https://brasilapi.com.br/api/cnpj/v1/{c}", _parse_brasilapi),
        (f"https://publica.cnpj.ws/cnpj/{c}", _parse_cnpjws),
        (f"https://receitaws.com.br/v1/cnpj/{c}", _parse_receitaws),
    ]
    nao_encontrado = False
    for url, parser in fontes:
        try:
            r = requests.get(url, timeout=15, headers={"User-Agent": "onboarding-prestadores/1.0"})
            if r.status_code == 404:
                nao_encontrado = True
                continue
            r.raise_for_status()
            dados = parser(r.json())
            dados["status"] = "ok"
            return dados
        except LookupError:
            nao_encontrado = True
        except Exception:
            continue
    return {"status": "nao_encontrado" if nao_encontrado else "indisponivel"}


@st.cache_data(ttl=86400, show_spinner=False)
def consultar_cep(cep):
    """ViaCEP com reserva na BrasilAPI. Retorna dict com uf, cidade, bairro, logradouro ou None."""
    c = so_digitos(cep)
    if len(c) != 8:
        return None
    fontes = [
        (f"https://viacep.com.br/ws/{c}/json/",
         lambda d: None if d.get("erro") else {"uf": d.get("uf", ""), "cidade": d.get("localidade", ""),
                                               "bairro": d.get("bairro", ""), "logradouro": d.get("logradouro", "")}),
        (f"https://brasilapi.com.br/api/cep/v2/{c}",
         lambda d: {"uf": d.get("state", ""), "cidade": d.get("city", ""),
                    "bairro": d.get("neighborhood", ""), "logradouro": d.get("street", "")}),
    ]
    for url, parser in fontes:
        try:
            r = requests.get(url, timeout=10, headers={"User-Agent": "onboarding-prestadores/1.0"})
            if r.status_code == 200:
                dados = parser(r.json())
                if dados and dados.get("cidade"):
                    return dados
        except Exception:
            continue
    return None


@st.cache_data(ttl=7 * 86400, show_spinner=False)
def _baixar_cidades(uf):
    """Municípios da UF (IBGE, com reserva na BrasilAPI). Falha não fica em cache."""
    fontes = [
        (f"https://servicodados.ibge.gov.br/api/v1/localidades/estados/{uf}/municipios", lambda d: d["nome"]),
        (f"https://brasilapi.com.br/api/ibge/municipios/v1/{uf}", lambda d: d["nome"].title()),
    ]
    for url, nome in fontes:
        try:
            r = requests.get(url, timeout=10, headers={"User-Agent": "onboarding-prestadores/1.0"})
            if r.status_code == 200 and r.json():
                return sorted({nome(d) for d in r.json()}, key=_cabecalho)
        except Exception:
            continue
    raise RuntimeError("lista de cidades indisponível")


def cidades_uf(uf):
    if not uf:
        return []
    try:
        return _baixar_cidades(uf)
    except Exception:
        return []


def campo_regiao(c_uf, c_cid, chave, uf_atual="", cidade_atual="", obrigatorio=False, erros=None):
    """UF e cidade em listas: a cidade depende do estado escolhido. Dá para digitar se a cidade não estiver na lista.
    Retorna (uf, cidade)."""
    erros = erros or {}
    marca = " *" if obrigatorio else ""
    uf = c_uf.selectbox(f"Região · UF{marca}", UFS[1:], index=UFS[1:].index(uf_atual) if uf_atual in UFS[1:] else None,
                        placeholder="UF", key=f"{chave}_uf")
    mostrar_erro(c_uf, erros.get("uf"))
    lista = cidades_uf(uf)
    if uf != uf_atual:
        cidade_atual = ""  # trocou o estado: a cidade gravada não vale mais
    if cidade_atual and cidade_atual not in lista:
        lista = [cidade_atual] + lista
    cidade = c_cid.selectbox(
        f"Região · Cidade{marca}", lista, index=lista.index(cidade_atual) if cidade_atual in lista else None,
        placeholder="Escolha a cidade (pode digitar para buscar)" if uf else "Escolha primeiro a UF",
        disabled=not uf, accept_new_options=True, key=f"{chave}_cid_{uf or 'sem'}")
    mostrar_erro(c_cid, erros.get("cidade"))
    cidade = (cidade or "").strip()
    if cidade and cidade not in lista:
        cidade = titulo_nome(cidade)
    return uf or "", cidade


def fmt_cep(c):
    c = so_digitos(c)
    return f"{c[:5]}-{c[5:]}" if len(c) == 8 else c


def montar_endereco(d):
    linha = ", ".join(x for x in [d["logradouro"], d["numero"]] if x)
    if d["complemento"]:
        linha += f" - {d['complemento']}"
    partes = [linha, d["bairro"], "/".join(x for x in [d["cidade"], d["uf"]] if x)]
    if d["cep"]:
        partes.append(f"CEP {fmt_cep(d['cep'])}")
    return " · ".join(x for x in partes if x)


REGIMES = ["MEI", "Simples Nacional (ME/EPP)", "Outro (Lucro Presumido ou Real)"]


def aceita_mei(vaga):
    return vaga in VAGAS_ACEITAM_MEI


def avaliar_regras(is_mei, tem_cnae, situacao="ATIVA", vaga=""):
    """Aplica as regras de negócio. Retorna (apto, lista_de_pendências)."""
    pendencias = []
    if situacao and situacao != "ATIVA":
        pendencias.append(f"O CNPJ está com situação cadastral **{situacao}**. Ele precisa estar **ATIVO**.")
    if is_mei and not aceita_mei(vaga):
        pendencias.append(
            "Sua empresa está enquadrada como **MEI**, o que não é aceito para esta parceria. "
            "Solicite o desenquadramento do MEI e a migração para ME (Empresário Individual), "
            "SLU ou LTDA junto ao seu contador ou ao Portal do Simples Nacional."
        )
    if not tem_cnae:
        pendencias.append(
            f"O CNAE **{fmt_cnae(CNAE_EXIGIDO)} (Promoção de vendas)** não consta no seu CNPJ. "
            "Solicite ao seu contador a inclusão desse CNAE (principal ou secundário) "
            "por meio de alteração cadastral na Junta Comercial / Redesim."
        )
    return (len(pendencias) == 0, pendencias)


AVISO_SEM_MEI = """
**Importante: a parceria NÃO aceita MEI (Microempreendedor Individual).**
O MEI não permite a atividade de promoção de vendas nos moldes da parceria e tem limite de faturamento baixo.
"""

AVISO_COM_MEI = """
**Para esta vaga o MEI é aceito.** Se preferir, abra como MEI com o CNAE abaixo; os modelos a seguir também servem.
"""

ORIENTACOES_SEM_CNPJ = """
**Modelos jurídicos recomendados**
- **ME – Empresário Individual (EI):** abertura simples, sem sócios; o patrimônio pessoal não é separado do da empresa.
- **SLU – Sociedade Limitada Unipessoal:** um único dono com patrimônio pessoal protegido e sem capital mínimo. *Costuma ser a opção mais indicada.*
- **LTDA – Sociedade Limitada:** quando houver dois ou mais sócios.
- **EPP – Empresa de Pequeno Porte:** é um porte (faturamento de R$ 360 mil a R$ 4,8 milhões/ano), aplicável a qualquer um dos modelos acima.

**Regime tributário**
- ✅ **Simples Nacional (recomendado):** guia única (DAS), menor burocracia e alíquotas iniciais reduzidas.
- **Lucro Presumido:** pode compensar com faturamento mais alto ou margens elevadas; avalie com o contador.
- **Lucro Real:** obrigatório acima de R$ 78 milhões/ano; raramente indicado para prestadores.

**Atividade obrigatória:** inclua o CNAE **7319-0/02 – Promoção de vendas** (principal ou secundário).

Depois de abrir a empresa, volte a este formulário com o mesmo código de acesso e informe o CNPJ.
"""


# =============================================================================
# ETAPA ATUAL / PROGRESSO
# =============================================================================
def cnpj_declarado(r):
    """CNPJ que não estava nas bases públicas e ainda não foi conferido pelo RH no cartão."""
    return r["possui_cnpj"] == SIM and "declara" in r["fonte_validacao"].lower()


def cnpj_pendente(r):
    return r["cnpj_apto"] != SIM or cnpj_declarado(r)


def etapas_concluidas(r):
    """Situação de cada etapa de onboarding. As etapas correm em paralelo, em qualquer ordem."""
    return {
        2: r["doc_status"] in DOCS_LIBERADAS,
        3: bool(r["form_enviado_em"]) and not cnpj_pendente(r),
        4: r["contrato_assinado"] == SIM,
        5: all(resolvido(r[k]) for k in ITENS_ACESSOS),
        6: bool(r["padrinho"]) and all(resolvido(r[k]) for k in ("onb_material", "onb_metas", "onb_cultura")),
    }


ITENS_ACESSOS = ("ti_email", "ti_looker", "ti_propostas", "mat_computador", "mat_celular", "mat_uniforme")
NOMES_CURTOS = {2: "Documentos", 3: "CNPJ/Formulário", 4: "Contrato", 5: "Acessos", 6: "Integração"}


def pendencias(r):
    return [NOMES_CURTOS[k] for k, ok in etapas_concluidas(r).items() if not ok]


def fase(r):
    """1 = entrevista, 2 = onboarding, 8 = ativo."""
    if r["status_final"] == STATUS_ATIVO:
        return 8
    if r["status_entrevista"] != "Aprovado":
        return 1
    return 2


def rotulo_etapa(r):
    f = fase(r)
    if f == 8:
        return STATUS_ATIVO
    if f == 1:
        fase_nome = "Triagem" if r["status_entrevista"] in STATUS_TRIAGEM else "Entrevistas"
        return f"1. {fase_nome} ({r['status_entrevista'] or '-'})"
    pend = pendencias(r)
    if not pend:
        return "Onboarding concluído · aguardando início"
    return "Onboarding · falta: " + ", ".join(pend)




# =============================================================================
# VISUAL (CSS, chips, progresso)
# =============================================================================
CSS = """
<style>
.block-container {padding-top: 3.2rem; max-width: 1600px;}
[data-testid="stSidebar"][data-collapsed="false"] {width: 220px !important; min-width: 220px !important;}
[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {padding: 1rem .8rem;}
[data-testid="stSidebar"] .stButton button {width: 100%; justify-content: flex-start; padding: 6px 12px;
                                            min-height: 2.3rem; border-radius: 8px;}
[data-testid="stSidebar"] .stButton button > div {justify-content: flex-start; width: 100%;}
[data-testid="stSidebar"] .stButton button p {font-size: .9rem; white-space: nowrap; text-align: left;}
[data-testid="stSidebar"] button[kind="tertiary"]:hover {background: #E0E7FF;}
[data-testid="stSidebarCollapseButton"] {visibility: visible !important; opacity: 1 !important; display: flex !important;}
[data-testid="stSidebar"] hr {margin: .6rem 0;}
.marca {font-weight: 750; font-size: 1.05rem; color: #1F2937; margin: 0 0 12px 4px;}
.topo-pagina {margin: 0 0 14px;}
.topo-pagina h2 {font-size: 1.5rem; font-weight: 750; color: #1F2937; padding: 0; margin: 0;}
.topo-pagina p {color: #6B7280; margin: 2px 0 0; font-size: .92rem;}
.stTabs [role="tablist"] {gap: 6px; flex-wrap: wrap; border-bottom: none;}
.stTabs [data-testid="stTab"] {background: #fff; border: 1px solid #E5E7EB; border-radius: 10px;
                            padding: 6px 14px; height: auto; margin: 0;}
.stTabs [data-testid="stTab"][aria-selected="true"] {background: #4F46E5; border-color: #4F46E5;}
.stTabs [data-testid="stTab"][aria-selected="true"] p {color: #fff;}
.stTabs .react-aria-SelectionIndicator {display: none;}
h1, h2, h3 {letter-spacing: -0.01em;}
.hero {background: linear-gradient(135deg, #4F46E5 0%, #7C3AED 100%); color: #fff;
       padding: 20px 26px; border-radius: 16px; margin-bottom: 18px;}
.hero h2 {color: #fff; margin: 0; font-size: 1.55rem; font-weight: 700; padding: 0;}
.hero p {margin: 6px 0 0; opacity: .92; font-size: .92rem;}
.hero code {background: rgba(255,255,255,.18); color: #fff; padding: 1px 8px; border-radius: 6px;}
.kpis {display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 18px;}
.kpi {background: #fff; border: 1px solid #E5E7EB; border-radius: 14px; padding: 12px 16px;}
.kpi b {font-size: 1.6rem; display: block; line-height: 1.2; color: #111827;}
.kpi b.txt {font-size: 1.15rem; padding: 6px 0 3px;}
.kpi span {color: #6B7280; font-size: .8rem;}
.kb-head {display: flex; justify-content: space-between; align-items: center; padding: 8px 12px;
          border-radius: 10px; font-weight: 600; font-size: .86rem; color: #fff; margin-bottom: 6px;}
.kb-count {background: rgba(255,255,255,.28); border-radius: 999px; padding: 0 9px; font-size: .78rem;}
.kb-vazio {color: #9CA3AF; font-size: .8rem; text-align: center; padding: 14px 0;}
.card-nome {font-weight: 650; font-size: .93rem; color: #111827; margin-bottom: 1px;}
.card-sub {color: #6B7280; font-size: .76rem; margin-bottom: 6px;}
.chip {display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: .69rem;
       font-weight: 600; margin: 0 4px 4px 0; white-space: nowrap;}
.chip-ok {background: #DCFCE7; color: #166534;}
.chip-pend {background: #F3F4F6; color: #4B5563;}
.chip-warn {background: #FEF3C7; color: #92400E;}
.chip-bad {background: #FEE2E2; color: #991B1B;}
.chip-info {background: #E0E7FF; color: #3730A3;}
.dots {display: flex; gap: 3px; margin: 4px 0 2px;}
.dots span {flex: 1; height: 5px; border-radius: 3px; background: #E5E7EB;}
.dots span.on {background: #22C55E;}
.passos {display: flex; flex-wrap: wrap; gap: 6px; margin: 0 0 12px;}
.passo {padding: 5px 12px; border-radius: 999px; font-size: .8rem; font-weight: 600;
        background: #F3F4F6; color: #4B5563; border: 1px solid #E5E7EB;}
.passo.ok {background: #DCFCE7; color: #166534; border-color: #BBF7D0;}
.resp-topo {padding: 10px 14px; border-radius: 10px; margin: 0 0 10px; font-size: .95rem;}
.resp-topo.voce {background: #FEF3C7; color: #78350F;}
.resp-topo.nos {background: #E0E7FF; color: #312E81;}
.resp-topo.ok {background: #DCFCE7; color: #14532D;}
.resps {display: flex; flex-direction: column; gap: 6px; margin: 0 0 16px;}
.resp {display: flex; gap: 12px; align-items: flex-start; padding: 10px 12px; border-radius: 10px;
       border: 1px solid #E5E7EB; border-left-width: 5px; background: #FFFFFF;}
.resp.ok {border-left-color: #22C55E; background: #F7FEF9;}
.resp.voce {border-left-color: #F59E0B; background: #FFFBEB; border-color: #FCD34D;}
.resp.nos {border-left-color: #6366F1;}
.resp-n {flex: 0 0 26px; height: 26px; border-radius: 50%; background: #F3F4F6; color: #374151;
         display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: .85rem;}
.resp.ok .resp-n {background: #DCFCE7; color: #166534;}
.resp.voce .resp-n {background: #FDE68A; color: #78350F;}
.resp.nos .resp-n {background: #E0E7FF; color: #3730A3;}
.resp-txt {flex: 1; min-width: 0;}
.resp-nome {font-weight: 600; color: #111827; display: flex; flex-wrap: wrap; gap: 4px 10px; align-items: center;}
.resp-selo {font-size: .75rem; font-weight: 600; padding: 2px 8px; border-radius: 999px; background: #F3F4F6; color: #4B5563;}
.resp.ok .resp-selo {background: #DCFCE7; color: #166534;}
.resp.voce .resp-selo {background: #FDE68A; color: #78350F;}
.resp.nos .resp-selo {background: #E0E7FF; color: #3730A3;}
.resp-det {font-size: .85rem; color: #4B5563; margin-top: 2px;}
[class*="st-key-celwrap"] [data-testid="stHorizontalBlock"] {flex-wrap: nowrap; gap: 8px;}
[class*="st-key-celwrap"] [data-testid="stColumn"]:first-child {flex: 0 0 56px !important; min-width: 56px !important;}
[class*="st-key-celwrap"] [data-testid="stColumn"]:last-child {flex: 1 1 auto !important; min-width: 0 !important;}
.cel-rotulo {font-size: .875rem; color: #1F2937; margin-bottom: 2px;}
.cel-ajuda {font-size: .8rem; color: #6B7280; margin-bottom: 6px;}
.cel-ddi {background: #EEF0F7; border-radius: 8px; height: 2.5rem; display: flex; align-items: center;
          justify-content: center; font-size: 1.3rem; margin-bottom: 1rem;}
.item-ck {font-size: .95rem; color: #1F2937; padding: 6px 0;}
.erro-campo {color: #B91C1C; font-size: .8rem; margin: -10px 0 8px;}
.campos {display: grid; grid-template-columns: 170px 1fr; gap: 4px 12px; font-size: .9rem; margin-bottom: 8px;}
.campos .k {color: #6B7280;}
.campos .v {color: #111827; word-break: break-word;}
</style>
"""

# Tela do prestador: sem barra lateral e com o login em destaque.
CSS_CANDIDATO = """
<style>
[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"], [data-testid="stExpandSidebarButton"] {display: none;}
.st-key-btn_acesso_rh, .st-key-btn_voltar_cand {position: fixed; top: 58px; right: 22px; z-index: 999990; width: auto;}
.st-key-btn_acesso_rh button, .st-key-btn_voltar_cand button {color: #9CA3AF; font-size: .78rem; min-height: 0; padding: 2px 6px;}
.st-key-btn_acesso_rh button p, .st-key-btn_voltar_cand button p {font-size: .78rem;}
.st-key-btn_acesso_rh button:hover, .st-key-btn_voltar_cand button:hover {color: #4F46E5;}
.login-cand {text-align: center; margin: 7vh 0 22px;}
.login-icone {font-size: 3.6rem; line-height: 1; margin-bottom: 10px;}
.login-cand h1 {font-size: 2.5rem; font-weight: 800; color: #1F2937; padding: 0; margin: 0 0 10px; letter-spacing: -0.02em;}
.login-cand p {font-size: 1.15rem; color: #6B7280; margin: 0;}
.st-key-login_cand {background: #fff; border: 1px solid #E5E7EB; border-radius: 20px; padding: 28px 30px 30px;
                    box-shadow: 0 12px 32px rgba(79, 70, 229, .10);}
.st-key-login_cand label p {font-size: 1.05rem; font-weight: 600; color: #374151;}
.st-key-login_cand input {font-size: 1.25rem; padding: 14px 16px;}
.st-key-login_cand [data-testid="stFormSubmitButton"] button {min-height: 3.4rem; border-radius: 12px; margin-top: 8px;}
.st-key-login_cand [data-testid="stFormSubmitButton"] button p {font-size: 1.2rem; font-weight: 700;}
</style>
"""

KANBAN = [
    ("triagem", "🔎 Triagem", "#64748B"),
    ("entrevista", "🗣️ Entrevista", "#6366F1"),
    (2, "📂 Validação de documentos", "#14B8A6"),
    (3, "📝 Formalização", "#0EA5E9"),
    (4, "✍️ Contrato", "#F59E0B"),
    (5, "💻 Acessos e materiais", "#8B5CF6"),
    (6, "🤝 Integração", "#EC4899"),
    (7, "🚀 Início / Ativos", "#22C55E"),
]


def avisar(msg, icone="✅"):
    """Guarda um aviso para aparecer como notificação no canto da tela depois do st.rerun()."""
    st.session_state["_aviso"] = (msg, icone)


def mostrar_aviso():
    aviso = st.session_state.pop("_aviso", None)
    if aviso:
        st.toast(aviso[0], icon=aviso[1])
    ok, erro = st.session_state.pop("_email_ok", None), st.session_state.pop("_email_erro", None)
    if st.session_state.get("rh_ok"):  # o candidato não precisa saber do e-mail interno
        if ok:
            st.toast("Resumo enviado por e-mail.", icon="📧")
        if erro:
            st.toast(f"Não consegui enviar o resumo por e-mail: {erro}", icon="⚠️")


def html(txt):
    st.markdown(txt, unsafe_allow_html=True)


def esc(txt):
    return (str(txt or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def chip(txt, tipo="pend"):
    return f'<span class="chip chip-{tipo}">{esc(txt)}</span>'


def coluna_kanban(r):
    """O card fica na primeira etapa ainda pendente; as demais aparecem nos indicadores."""
    if r["status_final"] == STATUS_ATIVO:
        return 7
    if r["status_entrevista"] in STATUS_TRIAGEM or not r["status_entrevista"]:
        return "triagem"
    if r["status_entrevista"] != "Aprovado":
        return "entrevista"
    for k, ok in etapas_concluidas(r).items():
        if not ok:
            return k
    return 7


def passos_html(r):
    feitas = etapas_concluidas(r)
    itens = [f'<span class="passo ok">1 · Entrevista ✓</span>' if r["status_entrevista"] == "Aprovado"
             else f'<span class="passo">1 · Entrevista ({esc(r["status_entrevista"])})</span>']
    for k, ok in feitas.items():
        itens.append(f'<span class="passo{" ok" if ok else ""}">{k} · {NOMES_CURTOS[k]}{" ✓" if ok else ""}</span>')
    ativo = r["status_final"] == STATUS_ATIVO
    itens.append(f'<span class="passo{" ok" if ativo else ""}">7 · Início{" ✓" if ativo else ""}</span>')
    return '<div class="passos">' + "".join(itens) + "</div>"


def quem_responde(r):
    """Para o candidato: situação de cada etapa e com quem está a pendência (ok | voce | nos)."""
    feitas = etapas_concluidas(r)
    form = bool(r["form_enviado_em"])
    itens = [(1, "Entrevista", "ok", "Aprovado na entrevista.")]

    if feitas[2]:
        itens.append((2, "Documentos", "ok", "Documentos aprovados."))
    elif r["doc_status"] == "Reprovada":
        itens.append((2, "Documentos", "voce", f"Ajuste pedido pelo RH: {r['doc_obs'] or 'fale com o RH.'}"))
    elif not form:
        itens.append((2, "Documentos", "voce", "Envie seus documentos junto com o formulário."))
    else:
        itens.append((2, "Documentos", "nos", "Estamos conferindo os seus documentos."))

    if feitas[3]:
        itens.append((3, "Seus dados e CNPJ", "ok", "Dados pessoais e CNPJ recebidos."))
    elif not form:
        itens.append((3, "Seus dados e CNPJ", "voce", "Preencha o formulário abaixo com seus dados e o CNPJ."))
    elif r["possui_cnpj"] != SIM:
        itens.append((3, "Seus dados e CNPJ", "voce", "Abra o CNPJ e informe o número aqui."))
    elif r["cnpj_apto"] != SIM:
        itens.append((3, "Seus dados e CNPJ", "voce", "Regularize o CNPJ e valide de novo."))
    else:
        itens.append((3, "Seus dados e CNPJ", "nos", "Estamos conferindo o seu Cartão CNPJ."))

    if feitas[4]:
        itens.append((4, "Contrato", "ok", "Contrato assinado."))
    elif r["contrato_enviado"] == SIM:
        itens.append((4, "Contrato", "voce", "Assine o contrato que enviamos por e-mail e devolva ao RH."))
    else:
        itens.append((4, "Contrato", "nos", "Vamos preparar e enviar o seu contrato para assinatura."))

    itens.append((5, "Acessos e materiais", "ok", "Acessos liberados e materiais entregues.") if feitas[5]
                 else (5, "Acessos e materiais", "nos",
                       "Vamos criar seus acessos (e-mail, Looker, propostas) e separar computador, celular e uniforme."))
    itens.append((6, "Integração", "ok", "Integração concluída.") if feitas[6]
                 else (6, "Integração", "nos", "Vamos agendar sua integração e apresentar seu padrinho."))
    if r["status_final"] == STATUS_ATIVO:
        itens.append((7, "Início", "ok", "Onboarding concluído."))
    else:
        itens.append((7, "Início", "nos", "Liberamos o seu início quando as etapas acima estiverem concluídas."))
    return itens


SELO_RESP = {"ok": ("✅", "Concluída"), "voce": ("👉", "Pendente com você"), "nos": ("⏳", "Com a nossa equipe")}


def responsaveis_html(r):
    itens = quem_responde(r)
    n_voce = sum(1 for i in itens if i[2] == "voce")
    n_nos = sum(1 for i in itens if i[2] == "nos")
    if n_voce:
        topo = (f'<div class="resp-topo voce">👉 <b>{n_voce} {"etapa depende" if n_voce == 1 else "etapas dependem"} '
                f'de você</b> · ⏳ {n_nos} com a nossa equipe</div>')
    elif n_nos:
        topo = '<div class="resp-topo nos">⏳ <b>Nada pendente com você agora.</b> O restante está com a nossa equipe.</div>'
    else:
        topo = '<div class="resp-topo ok">✅ <b>Todas as etapas concluídas.</b></div>'
    linhas = "".join(
        f'<div class="resp {s}"><div class="resp-n">{n}</div><div class="resp-txt"><div class="resp-nome">{nome}'
        f'<span class="resp-selo">{SELO_RESP[s][0]} {SELO_RESP[s][1]}</span></div>'
        f'<div class="resp-det">{esc(det)}</div></div></div>'
        for n, nome, s, det in itens)
    return topo + f'<div class="resps">{linhas}</div>'


def campos_html(d):
    linhas = "".join(f'<div class="k">{esc(k)}</div><div class="v">{esc(v) or "—"}</div>' for k, v in d.items())
    return f'<div class="campos">{linhas}</div>'


def barra_progresso(r):
    """Versão para o candidato: com quem está cada etapa, ou só a entrevista enquanto não aprovado."""
    html(responsaveis_html(r) if r["status_entrevista"] == "Aprovado" else passos_html(r))


# =============================================================================
# VISÃO DO CANDIDATO
# =============================================================================
@st.dialog("Dados enviados ✅")
def dialogo_envio(info):
    if info["apto"]:
        st.markdown("Recebemos seus **dados pessoais e o Cartão CNPJ**. 🎉")
        st.markdown("O RH vai conferir a documentação e falar com você sobre o contrato e os próximos passos.")
    elif info["possui"] == "Não":
        st.markdown("Recebemos seus **dados pessoais**.")
        st.markdown("Assim que abrir o CNPJ (com o CNAE 7319-0/02, seguindo as orientações do formulário), volte aqui com o mesmo "
                    "código de acesso e informe o número.")
    else:
        st.markdown("Recebemos seus **dados pessoais**.")
        st.markdown("Seu CNPJ ainda precisa de ajustes. Quando regularizar, volte aqui com o mesmo código e "
                    "valide de novo.")
    if st.button("Entendi", type="primary", width="stretch"):
        st.rerun()


def pendencias_cnpj(r):
    if r["possui_cnpj"] == "Não":
        tipos = "MEI, ME, SLU ou LTDA" if aceita_mei(r["vaga"]) else "ME, SLU ou LTDA (não pode ser MEI)"
        return [f"Você informou que ainda não tem CNPJ. Abra a empresa como {tipos}, "
                f"com o CNAE {fmt_cnae(CNAE_EXIGIDO)} (Promoção de vendas)."]
    _, pend = avaliar_regras(r["is_mei"] == SIM, r["tem_cnae"] == SIM, r["situacao_cnpj"], r["vaga"])
    return pend or ["Confira o CNPJ informado e valide de novo."]


def botao_acesso_rh():
    """Botão discreto no canto superior direito que leva ao login do RH."""
    if st.button("Acesso RH", key="btn_acesso_rh", type="tertiary"):
        st.session_state["modo"] = "rh"
        st.rerun()


def tela_candidato():
    pid = st.session_state.get("cand_id")
    if not pid:
        botao_acesso_rh()
        _, meio, _ = st.columns([1, 1.6, 1])
        with meio:
            html('<div class="login-cand"><div class="login-icone">🤝</div>'
                 '<h1>Bem-vindo ao seu onboarding</h1>'
                 '<p>Digite o código de acesso que você recebeu do RH e o seu e-mail para continuar.</p></div>')
        with meio, st.container(key="login_cand"), st.form("form_login_cand", border=False):
            codigo = st.text_input("Código de acesso", placeholder="Ex.: A1B2C3").strip().upper()
            email = st.text_input("E-mail", placeholder="seu@email.com").strip().lower()
            if st.form_submit_button("Acessar meu onboarding", type="primary", width="stretch"):
                df = carregar()
                achou = df[(df["codigo_acesso"] == codigo) & (df["email"] == email)]
                if achou.empty:
                    st.error("Código ou e-mail não conferem. Verifique com o RH.")
                else:
                    st.session_state["cand_id"] = achou.iloc[0]["id"]
                    st.rerun()
        return

    r = buscar(pid)
    if r is None:
        st.session_state.pop("cand_id", None)
        st.rerun()

    info_envio = st.session_state.pop("_envio_cand", None)
    if info_envio:
        dialogo_envio(info_envio)

    topo1, topo2 = st.columns([5, 1])
    with topo1:
        html(f'<div class="hero"><h2>Olá, {esc(r["nome"].split(" ")[0])}!</h2>'
             f'<p>{esc(r["vaga"])} · acompanhe aqui o seu onboarding.</p></div>')
    if topo2.button("Sair", width="stretch"):
        st.session_state.pop("cand_id", None)
        st.rerun()
    barra_progresso(r)

    if r["status_entrevista"] != "Aprovado":
        msgs = {
            "Em Triagem": "Recebemos seu currículo e ele está em análise. Aguarde o contato do RH.",
            "Em Entrevista": "Seu processo ainda está na fase de entrevistas. Aguarde o contato do RH.",
            "Banco de Espera": "Você está no nosso banco de espera. Entraremos em contato assim que houver oportunidade.",
            "Sem Resposta": "Tentamos falar com você e não tivemos retorno. Fale com o RH para seguir com o processo.",
            "Reprovado": "Agradecemos sua participação. Neste momento não seguiremos com o seu processo.",
            "Candidato Desistiu": "Seu processo foi encerrado. Se quiser retomar, fale com o RH.",
        }
        st.info(msgs.get(r["status_entrevista"], "Aguarde o contato do RH."))
        return

    if r["status_final"] == STATUS_ATIVO:
        st.success("🎉 Seu onboarding foi concluído. Boas-vindas e boas vendas!")
        return

    bloqueado = r["form_enviado_em"] and r["cnpj_apto"] == SIM and r["doc_status"] != "Reprovada"
    if bloqueado:
        st.success("Recebemos seus dados e documentos. O RH vai conduzir as próximas etapas com você.")
        if r["padrinho"]:
            st.write(f"**Seu padrinho no primeiro mês:** {r['padrinho']}")
        with st.expander("Ver dados enviados"):
            html(campos_html({"Nome": r["nome_completo"], "CPF": r["cpf"], "E-mail": r["email"],
                              "Telefone pessoal": r["telefone"], "CNPJ": fmt_cnpj(r["cnpj"]),
                              "Razão social": r["razao_social"]}))
        return

    if r["doc_status"] != "Reprovada" and r["form_enviado_em"]:
        st.success(f"✅ Recebemos seus dados pessoais em {data_br(r['form_enviado_em'])}.")
        with st.container(border=True):
            st.markdown("##### ⚠️ Falta regularizar o CNPJ")
            for p in pendencias_cnpj(r):
                st.markdown(f"- {p}")
            st.caption("Quando estiver tudo certo, abra a seção abaixo, informe o CNPJ e envie de novo.")
        with st.expander("✏️ Atualizar meus dados ou informar o CNPJ"):
            formulario_candidato(r)
        return

    if r["doc_status"] == "Reprovada":
        st.error(f"O RH pediu ajustes na sua documentação: {r['doc_obs'] or 'veja com o RH.'}")
    with st.container(border=True):
        formulario_candidato(r)


def campos_endereco(r, k, erros=None):
    """Campos de endereço. Ao informar o CEP (Enter ou sair do campo), preenche estado, cidade, bairro e rua."""
    campos = ["cep", "uf", "cidade", "bairro", "logradouro", "numero", "complemento"]
    for c in campos:  # valores iniciais vêm do cadastro; depois o session_state manda
        st.session_state.setdefault(k(c), fmt_cep(r[c]) if c == "cep" else r[c])
    if st.session_state[k("uf")] not in UFS:
        st.session_state[k("uf")] = ""

    def ao_mudar_cep():
        dados = consultar_cep(st.session_state[k("cep")])
        st.session_state[k("cep_msg")] = "ok" if dados else "erro"
        if dados:
            st.session_state[k("cep")] = fmt_cep(st.session_state[k("cep")])
            for c, v in dados.items():
                if v:
                    st.session_state[k(c)] = v if c != "uf" or v in UFS else ""

    st.markdown("##### Endereço")
    if r["endereco"] and not r["logradouro"]:
        st.caption(f"Endereço informado antes: {r['endereco']}")
    c1, c2, c3 = st.columns([1, 1, 2])
    erros = erros or {}
    c1.text_input("CEP *", key=k("cep"), placeholder="00000-000", on_change=ao_mudar_cep,
                  help="Digite o CEP e aperte Enter: estado, cidade, bairro e rua são preenchidos sozinhos.")
    c2.selectbox("Estado *", UFS, key=k("uf"), placeholder="Selecione", format_func=lambda u: u or "Selecione")
    c3.text_input("Cidade *", key=k("cidade"))
    msg = st.session_state.get(k("cep_msg"))
    if msg == "ok":
        c1.caption("✅ Endereço encontrado")
    elif msg == "erro":
        c1.caption("⚠️ CEP não encontrado. Preencha à mão.")
    mostrar_erro(c1, erros.get("cep"))
    mostrar_erro(c2, erros.get("uf"))
    mostrar_erro(c3, erros.get("cidade"))
    c1, c2 = st.columns([1, 2])
    c1.text_input("Bairro *", key=k("bairro"))
    mostrar_erro(c1, erros.get("bairro"))
    c2.text_input("Endereço (rua, avenida...) *", key=k("logradouro"))
    mostrar_erro(c2, erros.get("logradouro"))
    c1, c2 = st.columns([1, 2])
    c1.text_input("Número *", key=k("numero"), placeholder="Ex.: 120 ou S/N",
                  on_change=formatar(k("numero"), lambda v: "S/N" if re.fullmatch(r"(?i)\s*s/?n\s*", v) else v.strip()))
    mostrar_erro(c1, erros.get("numero"))
    c2.text_input("Complemento", key=k("complemento"), placeholder="Apto, bloco, sala...")
    return {c: st.session_state[k(c)].strip() if isinstance(st.session_state[k(c)], str) else st.session_state[k(c)]
            for c in campos}


def formulario_candidato(r, prefixo="cand"):
    """Formulário da Etapa 3. Usado pelo candidato e, no painel, pelo RH em nome dele."""
    pid = r["id"]

    def k(nome):
        return f"{prefixo}_{nome}_{pid}"

    st.markdown("##### Dados pessoais")
    iniciais = {"nome": r["nome_completo"] or r["nome"], "cpf": fmt_cpf(r["cpf"]), "rg": r["rg"],
                "tel": fmt_tel(r["telefone"]), "email": r["email"]}
    for c, v in iniciais.items():
        st.session_state.setdefault(k(c), v)
    erros = st.session_state.get(k("erros"), {})
    # Uma linha de colunas por par de campos, para a ordem ficar certa no celular.
    c1, c2 = st.columns(2)
    nome_completo = c1.text_input("Nome completo *", key=k("nome"))
    mostrar_erro(c1, erros.get("nome"))
    cpf = c2.text_input("CPF *", placeholder="000.000.000-00", key=k("cpf"), on_change=formatar(k("cpf"), fmt_cpf))
    mostrar_erro(c2, erros.get("cpf"))
    c1, c2 = st.columns(2)
    rg = c1.text_input("RG *", key=k("rg"), placeholder="Ex.: MG-12.345.678")
    mostrar_erro(c1, erros.get("rg"))
    try:
        dn_padrao = date.fromisoformat(r["data_nascimento"]) if r["data_nascimento"] else date(1990, 1, 1)
    except ValueError:
        dn_padrao = date(1990, 1, 1)
    nasc = c2.date_input("Data de nascimento *", dn_padrao, min_value=date(1940, 1, 1),
                         max_value=date.today(), format="DD/MM/YYYY", key=k("nasc"))
    mostrar_erro(c2, erros.get("nasc"))
    c1, c2 = st.columns(2)
    telefone = campo_celular(c1, k("tel"), erros.get("tel"))
    email = c2.text_input("E-mail *", key=k("email"), placeholder="nome@email.com",
                          on_change=formatar(k("email"), lambda v: v.strip().lower()))
    mostrar_erro(c2, erros.get("email"))
    ec_idx = ESTADOS_CIVIS.index(r["estado_civil"]) if r["estado_civil"] in ESTADOS_CIVIS else 0
    c1, _ = st.columns(2)
    estado_civil = c1.selectbox("Estado civil *", ESTADOS_CIVIS, index=ec_idx, key=k("ec"))
    end = campos_endereco(r, k, erros)

    st.markdown("##### Documento de identificação")
    if r["doc_identidade"]:
        st.caption(f"✅ Documento já enviado: {nome_anexo(r, r['doc_identidade'])}. Anexe outro só se quiser substituir.")
    doc_id = st.file_uploader("CNH ou RG com CPF (PDF ou foto, frente e verso) *" if not r["doc_identidade"]
                              else "Substituir CNH ou RG com CPF (PDF ou foto)",
                              type=["pdf", "png", "jpg", "jpeg"], key=k("docid"))
    mostrar_erro(st, erros.get("docid"))
    if r["comprovante_residencia"]:
        st.caption(f"✅ Comprovante já enviado: {nome_anexo(r, r['comprovante_residencia'])}. "
                   "Anexe outro só se quiser substituir.")
    comp_res = st.file_uploader("Comprovante de residência (conta de luz, água, telefone etc., PDF ou foto) *"
                                if not r["comprovante_residencia"] else "Substituir comprovante de residência",
                                type=["pdf", "png", "jpg", "jpeg"], key=k("compres"))
    mostrar_erro(st, erros.get("compres"))

    st.markdown("##### Pessoa jurídica")
    possui = st.radio("Já possui CNPJ?", ["Sim", "Não"], horizontal=True,
                      index=0 if r["possui_cnpj"] != "Não" else 1, key=k("possui"))

    cnpj_info = {}
    arquivo = None
    apto = mantido = False

    if possui == "Não":
        st.info((AVISO_COM_MEI if aceita_mei(r["vaga"]) else AVISO_SEM_MEI) + ORIENTACOES_SEM_CNPJ)
        cnpj_info = {"possui_cnpj": "Não", "cnpj_apto": ""}
    else:
        st.session_state.setdefault(k("cnpj"), fmt_cnpj(r["cnpj"]))
        cnpj = st.text_input("CNPJ *", placeholder="00.000.000/0000-00", key=k("cnpj"),
                             on_change=formatar(k("cnpj"), fmt_cnpj))
        chave = f"cnpj_res_{pid}"
        if st.button("🔎 Validar CNPJ", key=k("validar")):
            if not cnpj_valido(cnpj):
                st.session_state[chave] = {"status": "invalido"}
            else:
                with st.spinner("Consultando a Receita Federal..."):
                    st.session_state[chave] = {**consultar_cnpj(so_digitos(cnpj)), "cnpj": so_digitos(cnpj)}

        res = st.session_state.get(chave)
        if res and res.get("cnpj") and res["cnpj"] != so_digitos(cnpj):
            res = None  # o CNPJ digitado mudou, precisa validar de novo

        rh = prefixo != "cand"
        # No painel, o CNPJ que o candidato já enviou vale como está; só revalida se o RH trocar o número.
        mantido = rh and not res and r["form_enviado_em"] and r["possui_cnpj"] == SIM and so_digitos(cnpj) == r["cnpj"]
        if mantido:
            resumo_declaracao_cnpj(r)
            st.caption("Para corrigir enquadramento ou CNAE, clique em **Validar CNPJ** e ajuste as respostas.")
            apto = r["cnpj_apto"] == SIM
        elif not res:
            st.caption("Clique em **Validar CNPJ** para conferirmos MEI e CNAE automaticamente.")
        elif res["status"] == "invalido":
            st.error("CNPJ inválido. Confira os números digitados.")
        else:
            # A consulta automática serve de referência; quem decide é a declaração do candidato,
            # porque as bases públicas demoram a refletir CNPJs novos, troca de regime e inclusão de CNAE.
            auto_mei = auto_cnae = None
            if res["status"] == "ok":
                cnaes = [res["cnae_principal"]] + res["cnaes_secundarios"]
                auto_cnae = CNAE_EXIGIDO in [so_digitos(x).zfill(7) for x in cnaes if x]
                auto_mei = res["is_mei"]
                situacao, fonte = res["situacao"], f"Automática ({res['fonte']})"
                st.write(f"**{res['razao_social']}** · {res['natureza_juridica']} · Situação: {situacao}")
                ref = [f"MEI: {'Sim' if auto_mei else 'Não'}" if auto_mei is not None else "MEI: não informado",
                       f"CNAE {fmt_cnae(CNAE_EXIGIDO)}: {'Sim' if auto_cnae else 'Não'}"]
                st.caption(f"Consulta automática ({res['fonte']}): " + " · ".join(ref) +
                           ". As bases públicas podem levar semanas para atualizar, então confirme abaixo.")
            else:
                if res["status"] == "nao_encontrado":
                    st.warning(
                        "Não encontramos este CNPJ nas bases públicas da Receita. **Isso é normal para CNPJs abertos "
                        "há poucas semanas**: essas bases são atualizadas cerca de uma vez por mês. "
                        "Responda abaixo e anexe o Cartão CNPJ; o RH vai conferir."
                    )
                else:
                    st.warning("Não conseguimos consultar a Receita agora. Responda abaixo e anexe o Cartão CNPJ; "
                               "o RH vai conferir.")
                situacao, fonte = "", "Declaração do candidato (CNPJ não confirmado na consulta automática)"
                res = {**res, "razao_social": "", "natureza_juridica": "", "cnae_principal": "", "cnaes_secundarios": []}

            st.markdown("**Informações da empresa** (estão no Cartão CNPJ)" if rh else
                        "**Confirme as informações da sua empresa** (estão no Cartão CNPJ)")
            col_a, col_b = st.columns(2)
            # padrão: o que o candidato já declarou antes; sem isso, o que a consulta trouxe
            regime_atual = r["regime_tributario"] if r["regime_tributario"] in REGIMES else (
                "MEI" if auto_mei else REGIMES[1])
            regime = col_a.radio("Enquadramento da empresa *", REGIMES, index=REGIMES.index(regime_atual),
                                 key=k(f"regime_{so_digitos(cnpj)}"))
            cnae_atual = (r["tem_cnae"] == SIM) if r["tem_cnae"] in (SIM, "Não") else bool(auto_cnae)
            tem_cnae = col_b.radio(f"Possui o CNAE {fmt_cnae(CNAE_EXIGIDO)} (Promoção de vendas)? *", ["Sim", "Não"],
                                   index=0 if cnae_atual else 1, horizontal=True,
                                   key=k(f"cnae_{so_digitos(cnpj)}")) == "Sim"
            is_mei = regime == "MEI"
            divergente = [nome for nome, auto, decl in (("MEI", auto_mei, is_mei), ("CNAE", auto_cnae, tem_cnae))
                          if auto is not None and auto != decl]
            declarado = res["status"] != "ok" or bool(divergente)
            if divergente:
                fonte = f"Declaração do candidato ({', '.join(divergente)} diferente da consulta {res['fonte']})"
                st.info("Diferente da consulta automática: confira no Cartão CNPJ na Etapa 2." if rh else
                        "Sua resposta é diferente da consulta automática. Tudo bem: o RH vai conferir no Cartão CNPJ.")

            apto, pend = avaliar_regras(is_mei, tem_cnae, situacao, r["vaga"])
            confirmou = True
            if apto and declarado and not rh:
                confirmou = st.checkbox("Declaro que essas informações conferem com o Cartão CNPJ que vou anexar.",
                                        key=k("declaro"))
            if apto and confirmou:
                st.success("O CNPJ atende aos requisitos. Anexe o Cartão CNPJ para concluir.")
                arquivo = st.file_uploader("Cartão CNPJ (PDF ou imagem) *", type=["pdf", "png", "jpg", "jpeg"],
                                           key=k("cartao"))
            elif apto:
                st.info("Marque a declaração acima para anexar o Cartão CNPJ.")
            else:
                st.error("O CNPJ precisa de regularização antes de seguir:")
                for p in pend:
                    st.markdown(f"- {p}")
                st.caption("Dá para enviar os dados pessoais agora e voltar com o CNPJ regularizado.")
            apto = apto and confirmou

            cnpj_info = {
                "possui_cnpj": "Sim", "cnpj": so_digitos(cnpj),
                "razao_social": res.get("razao_social", ""), "natureza_juridica": res.get("natureza_juridica", ""),
                "situacao_cnpj": situacao, "is_mei": SIM if is_mei else "Não", "regime_tributario": regime,
                "tem_cnae": SIM if tem_cnae else "Não",
                "cnae_principal": fmt_cnae(res["cnae_principal"]) if res.get("cnae_principal") else "",
                "cnaes_secundarios": ", ".join(fmt_cnae(x) for x in res.get("cnaes_secundarios", [])),
                "fonte_validacao": fonte, "cnpj_apto": SIM if apto else "Não",
            }

    st.divider()
    rotulo = "Enviar dados e documentos" if apto else "Enviar dados pessoais"
    if prefixo != "cand":
        rotulo = "Salvar Etapa 3"
    for e in st.session_state.get(k("erros_gerais"), []):
        st.error(e)
    if st.button(rotulo, type="primary", key=k("enviar")):
        por_campo = {
            "nome": erro_nome(nome_completo), "cpf": erro_cpf(cpf), "rg": erro_rg(rg),
            "nasc": erro_nascimento(nasc), "tel": erro_tel(telefone), "email": erro_email(email),
            "cep": erro_cep(end["cep"]), "uf": "" if end["uf"] else "Selecione o estado.",
            "cidade": erro_texto(end["cidade"]), "bairro": erro_texto(end["bairro"]),
            "logradouro": erro_texto(end["logradouro"], 3), "numero": erro_numero(end["numero"]),
            "docid": "" if doc_id is not None or r["doc_identidade"] else "Anexe a CNH ou o RG com CPF.",
            "compres": "" if comp_res is not None or r["comprovante_residencia"] else "Anexe o comprovante de residência.",
        }
        por_campo = {c: m for c, m in por_campo.items() if m}
        gerais = []
        if possui == "Sim" and not cnpj_info and not mantido:
            gerais.append("Valide o CNPJ antes de enviar.")
        if apto and arquivo is None and not r["cartao_cnpj"]:
            gerais.append("Anexe o Cartão CNPJ.")
        if por_campo:
            gerais.insert(0, "Corrija o campo marcado em vermelho." if len(por_campo) == 1
                          else f"Corrija os {len(por_campo)} campos marcados em vermelho.")
        if por_campo or gerais:
            # rerun para os avisos aparecerem embaixo de cada campo
            st.session_state[k("erros")], st.session_state[k("erros_gerais")] = por_campo, gerais
            st.rerun()
        st.session_state.pop(k("erros"), None)
        st.session_state.pop(k("erros_gerais"), None)

        campos = dict(
            nome_completo=titulo_nome(nome_completo), cpf=so_digitos(cpf), rg=rg.strip().upper(),
            data_nascimento=nasc.isoformat(), telefone=fmt_tel(telefone), email=email.strip().lower(),
            estado_civil=estado_civil, endereco=montar_endereco(end), form_enviado_em=agora(), **end, **cnpj_info,
        )
        if arquivo is not None:
            campos["cartao_cnpj"] = guardar_arquivo(pid, arquivo)
        if doc_id is not None:
            campos["doc_identidade"] = guardar_arquivo(f"{pid}_doc", doc_id)
        if comp_res is not None:
            campos["comprovante_residencia"] = guardar_arquivo(f"{pid}_res", comp_res)
        if apto and not mantido and r["doc_status"] != DOC_APROVADA_PEND:
            campos.update(doc_status="Pendente", doc_obs="")
        atualizar(pid, **campos)
        if prefixo == "cand":
            st.session_state["_envio_cand"] = {"apto": apto, "possui": possui}
        else:
            avisar("Etapa 3 salva." + ir_para_proxima(pid, 2, True))
        st.rerun()


# =============================================================================
# PAINEL DO RH
# =============================================================================
def login_rh():
    if st.session_state.get("rh_ok"):
        return True
    senha_cfg = secret("rh_password", "rh123")
    if st.button("← Acesso do prestador", key="btn_voltar_cand", type="tertiary"):
        st.session_state["modo"] = "candidato"
        st.rerun()
    html('<div class="hero"><h2>🔒 Painel de Controle · RH</h2><p>Acesso restrito à equipe de RH.</p></div>')
    _, meio, _ = st.columns([1, 2, 1])
    with meio:
        if senha_cfg == "rh123":
            st.caption("Senha de demonstração: **rh123** (defina `rh_password` em secrets para trocar).")
        with st.form("login_rh"):
            senha = st.text_input("Senha", type="password")
            if st.form_submit_button("Entrar", type="primary", width="stretch"):
                if senha == senha_cfg:
                    st.session_state["rh_ok"] = True
                    st.rerun()
                st.error("Senha incorreta.")
    return False


def tela_rh():
    if not login_rh():
        return
    pid = st.session_state.get("ficha")
    if pid and buscar(pid):
        ficha_prestador(buscar(pid))
        return
    st.session_state.pop("ficha", None)

    pagina = st.session_state.get("rh_pagina", MENU_RH[0][0])
    titulo, descricao, funcao = {p[0]: p[1:] for p in MENU_RH}[pagina]
    html(f'<div class="topo-pagina"><h2>{titulo}</h2><p>{descricao}</p></div>')
    funcao()


def menu_rh():
    """Menu lateral do painel RH. Clicar em uma página também fecha a ficha aberta."""
    atual = st.session_state.get("rh_pagina", MENU_RH[0][0])
    for chave, titulo, _, _ in MENU_RH:
        ativo = atual == chave and not st.session_state.get("ficha")
        if st.button(titulo, key=f"menu_{chave}", width="stretch", type="primary" if ativo else "tertiary"):
            st.session_state["rh_pagina"] = chave
            st.session_state.pop("ficha", None)
            st.rerun()


def kpis(df):
    ativos = int((df["status_final"] == STATUS_ATIVO).sum()) if not df.empty else 0
    em_ent = int(df["status_entrevista"].isin(["Em Entrevista", "Banco de Espera"]).sum()) if not df.empty else 0
    em_tri = int((df["status_entrevista"] == "Em Triagem").sum()) if not df.empty else 0
    onb = int(df.apply(lambda r: fase(r) == 2, axis=1).sum()) if not df.empty else 0
    pend_cnpj = int(df.apply(lambda r: fase(r) == 2 and bool(r["form_enviado_em"]) and cnpj_pendente(r),
                                  axis=1).sum()) if not df.empty else 0
    itens = [("Candidatos", len(df)), ("Em triagem", em_tri), ("Em entrevista", em_ent), ("Em onboarding", onb),
             ("CNPJ pendente", pend_cnpj), ("Ativos", ativos)]
    html('<div class="kpis">' + "".join(f'<div class="kpi"><b>{v}</b><span>{t}</span></div>' for t, v in itens)
         + "</div>")


def card_prestador(r):
    feitas = etapas_concluidas(r)
    chips = [chip(r["vaga"], "info")]
    if r["status_entrevista"] != "Aprovado":
        tipo = {"Reprovado": "bad", "Candidato Desistiu": "bad", "Banco de Espera": "warn", "Sem Resposta": "bad"}.get(r["status_entrevista"], "pend")
        chips.append(chip(r["status_entrevista"], tipo))
    if r["avaliacao_nota"]:
        chips.append(chip(f"Nota {r['avaliacao_nota']}", "info"))
    if fase(r) == 2 and r["form_enviado_em"] and cnpj_pendente(r):
        chips.append(chip("CNPJ pendente", "warn"))
    if r["doc_status"] == "Reprovada":
        chips.append(chip("Docs reprovados", "bad"))
    if r["status_final"] == STATUS_ATIVO:
        chips.append(chip("Ativo", "ok"))
    elif fase(r) == 2 and not pendencias(r):
        chips.append(chip("Pronto para iniciar", "ok"))
    dots = ""
    if fase(r) != 1:
        dots = '<div class="dots">' + "".join(
            f'<span class="{"on" if ok else ""}" title="{NOMES_CURTOS[k]}"></span>' for k, ok in feitas.items()) + "</div>"
    with st.container(border=True):
        html(f'<div class="card-nome">{esc(r["nome"])}</div>'
             f'<div class="card-sub">Código {esc(r["codigo_acesso"])}</div>{"".join(chips)}{dots}')
        if st.button("Abrir ficha", key=f"abrir_{r['id']}", width="stretch"):
            st.session_state["ficha"] = r["id"]
            st.rerun()


def quadro_kanban():
    df = carregar()
    kpis(df)
    if df.empty:
        st.info("Nenhum candidato ainda. Cadastre o primeiro em **➕ Novo candidato**, no menu lateral.")
        return
    f1, f2, f3 = st.columns([2, 2, 1.4])
    busca = f1.text_input("Buscar por nome ou código", key="kb_busca", placeholder="Digite para filtrar")
    vagas = ["Todas as vagas"] + sorted(v for v in df["vaga"].unique() if v)
    vaga = f2.selectbox("Vaga", vagas, key="kb_vaga")
    f3.write("")
    mostrar_fora = f3.toggle("Mostrar reprovados, desistentes e sem resposta", key="kb_fora")

    if busca:
        b = busca.strip().lower()
        df = df[df["nome"].str.lower().str.contains(b, regex=False) | df["codigo_acesso"].str.lower().str.contains(b)]
    if vaga != "Todas as vagas":
        df = df[df["vaga"] == vaga]
    if not mostrar_fora:
        df = df[~df["status_entrevista"].isin(STATUS_ENCERRADOS)]

    df = df.assign(_col=df.apply(coluna_kanban, axis=1) if not df.empty else [])
    st.caption("Cada card fica na primeira etapa pendente. As barrinhas mostram as etapas 2 a 6: "
               "verde é concluída. As etapas podem ser feitas em qualquer ordem dentro da ficha.")
    colunas = st.columns(len(KANBAN), gap="small")
    for (chave, titulo, cor), col in zip(KANBAN, colunas):
        itens = df[df["_col"] == chave] if not df.empty else df
        with col:
            html(f'<div class="kb-head" style="background:{cor}"><span>{titulo}</span>'
                 f'<span class="kb-count">{len(itens)}</span></div>')
            if itens.empty:
                html('<div class="kb-vazio">Nenhum</div>')
            for _, r in itens.sort_values("atualizado_em", ascending=False).iterrows():
                card_prestador(r.to_dict())


# =============================================================================
# LEITURA DO CURRÍCULO (preenche nome, e-mail e celular no cadastro)
# =============================================================================
# palavras sem acento que indicam título de seção ou endereço, nunca nome de pessoa
PALAVRAS_NAO_NOME = {"curriculo", "curriculum", "vitae", "resume", "resumo", "perfil", "dados", "pessoais",
                     "objetivo", "objetivos", "contato", "contatos", "endereco", "telefone", "email", "e-mail",
                     "experiencia", "experiencias", "formacao", "profissional", "profissionais", "brasileiro",
                     "brasileira", "solteiro", "solteira", "casado", "casada", "rua", "avenida", "cpf",
                     "competencias", "principais", "informacao", "informacoes", "interna", "academica",
                     "habilidades", "idiomas", "cursos", "qualificacoes", "gestao", "comercial", "vendas",
                     "gerente", "analista", "consultor", "consultora", "assistente", "coordenador",
                     "coordenadora", "supervisor", "supervisora", "horizonte", "paulo", "janeiro", "brasil",
                     "ambiente", "linkedin", "sobre", "mim", "complementar", "complementares"}


def texto_curriculo(nome_arquivo, conteudo):
    """Texto de um PDF ou DOCX ("" se não der para ler, ex.: PDF escaneado ou .doc antigo)."""
    from io import BytesIO

    try:
        if nome_arquivo.lower().endswith(".pdf"):
            from pypdf import PdfReader

            return "\n".join((p.extract_text() or "") for p in PdfReader(BytesIO(conteudo)).pages[:3])
        if nome_arquivo.lower().endswith(".docx"):
            import zipfile

            xml = zipfile.ZipFile(BytesIO(conteudo)).read("word/document.xml").decode("utf-8", "ignore")
            xml = re.sub(r"</w:p>|<w:br[^>]*/>|<w:tab[^>]*/>", "\n", xml)
            return re.sub(r"<[^>]+>", "", xml).replace("&amp;", "&")
    except Exception:
        return ""
    return ""


CONECTIVOS_NOME = {"de", "da", "do", "das", "dos", "e"}


def _sem_acento(v):
    import unicodedata

    return "".join(c for c in unicodedata.normalize("NFD", v.lower()) if unicodedata.category(c) != "Mn")


def _parece_nome(linha):
    palavras = linha.split(" ")
    if not 2 <= len(palavras) <= 6 or re.search(r"[\d@/|()]| - ", linha) or linha.endswith("."):
        return False
    if any(_sem_acento(p.strip(",.")) in PALAVRAS_NAO_NOME for p in palavras):
        return False
    if not all(re.fullmatch(r"[A-Za-zÀ-ÿ'´`]+", p) for p in palavras):
        return False
    # nome próprio: cada palavra com inicial maiúscula (ou tudo maiúsculo), exceto conectivos
    return all(p.lower() in CONECTIVOS_NOME or (len(p) >= 2 and p[0].isupper() and (p[1:].islower() or p.isupper()))
               for p in palavras) and not erro_nome(linha)


def _nome_curriculo(texto, email):
    """Nome do candidato no currículo, ou "" na dúvida (melhor deixar vazio do que preencher errado).

    Aceita a linha que bate com o usuário do e-mail; sem essa pista, só aceita um nome logo no topo.
    Também junta linhas seguidas de uma palavra só (layouts que quebram "JÉSSICA" / "PEREIRA").
    """
    usuario = _sem_acento(email.split("@")[0])
    linhas = [re.sub(r"\s+", " ", l).strip(" -|•:,") for l in texto.splitlines()]
    linhas = [l for l in linhas if l][:60]
    candidatos = []
    for i, linha in enumerate(linhas):
        opcoes = [linha]
        if " " not in linha:  # nome quebrado em várias linhas
            for k in (2, 3, 4):
                bloco = linhas[i:i + k]
                if len(bloco) == k and all(" " not in x for x in bloco):
                    opcoes.append(" ".join(bloco))
        for op in opcoes:
            if not _parece_nome(op):
                continue
            bate = sum(len(p) >= 3 and _sem_acento(p) in usuario for p in op.split(" ")
                       if p.lower() not in CONECTIVOS_NOME)
            if bate or i < 3:
                candidatos.append((-bate, i, -len(op), op))
    return titulo_nome(min(candidatos)[3]) if candidatos else ""


def dados_curriculo(texto):
    """Nome, e-mail e celular encontrados no texto do currículo (vazio quando não achar)."""
    achados = {}
    m = re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", texto)
    if m:
        achados["email"] = m.group(0).lower().rstrip(".")
    for m in re.finditer(r"(?:\+?55[\s.-]*)?\(?\b(\d{2})\)?[\s.-]*(9[\s.]?\d{4})[\s.-]*(\d{4})\b", texto):
        achados["tel"] = fmt_tel(m.group(1) + re.sub(r"\D", "", m.group(2)) + m.group(3))
        break
    nome = _nome_curriculo(texto, achados.get("email", ""))
    if nome:
        achados["nome"] = nome
    return achados


def ler_curriculo_novo():
    """Callback do upload no cadastro: preenche os campos ainda vazios com o que achar no currículo."""
    ss = st.session_state
    cv = ss.get(f"nc_cv_{ss.get('nc_versao', 0)}")
    if cv is None:
        ss.pop("nc_cv_msg", None)
        return
    achados = dados_curriculo(texto_curriculo(cv.name, cv.getvalue()))
    preenchidos = []
    for chave, campo, rotulo in (("nome", "nc_nome", "nome"), ("email", "nc_email", "e-mail"),
                                 ("tel", "nc_tel", "celular")):
        if achados.get(chave) and not ss.get(campo, "").strip():
            ss[campo] = achados[chave]
            preenchidos.append(rotulo)
    ss["nc_cv_msg"] = (("ok", "Preenchido pelo currículo: " + ", ".join(preenchidos) + ". Confira antes de cadastrar.")
                       if preenchidos else
                       ("info", "Não encontrei nome, e-mail ou celular novos no currículo. Preencha manualmente."))


def cadastrar_candidato():
    """Callback do botão Cadastrar: valida, grava e limpa o formulário."""
    ss = st.session_state
    erros = {
        "nc_nome": erro_nome(ss.get("nc_nome", "")),
        "nc_email": erro_email(ss.get("nc_email", "")),
        "nc_tel": erro_tel(ss.get("nc_tel", "")),
        "nc_vaga": "" if ss.get("nc_vaga") else "Selecione a vaga.",
        "nc_reg_uf": "" if ss.get("nc_reg_uf") else "Selecione o estado.",
        "nc_reg_cidade": "" if not ss.get("nc_reg_uf") or (ss.get(f"nc_reg_cid_{ss.get('nc_reg_uf')}") or "").strip()
        else "Escolha a cidade.",
    }
    email = ss.get("nc_email", "").strip().lower()
    if not erros["nc_email"] and (carregar()["email"] == email).any():
        erros["nc_email"] = "Já existe um candidato com esse e-mail."
    ss["nc_erros"] = {c: m for c, m in erros.items() if m}
    if ss["nc_erros"]:
        return
    nome = titulo_nome(ss["nc_nome"])
    novo = criar(nome, email, fmt_tel(ss["nc_tel"]), ss["nc_vaga"], ss.get("nc_status") or STATUS_ENTREVISTA[0],
                 ss[f"nc_reg_cid_{ss['nc_reg_uf']}"].strip(), ss["nc_reg_uf"])
    versao = ss.get("nc_versao", 0)
    anexos = {}
    if ss.get(f"nc_cv_{versao}") is not None:
        anexos["curriculo"] = guardar_arquivo(f"{novo['id']}_cv", ss[f"nc_cv_{versao}"])
    if ss.get(f"nc_av_{versao}") is not None:
        anexos["avaliacao"] = guardar_arquivo(f"{novo['id']}_avaliacao", ss[f"nc_av_{versao}"])
    if anexos:
        atualizar(novo["id"], **anexos)
    # Atribui valores vazios em vez de apagar as chaves: apagar não limpa o que já está na tela.
    ss.update(nc_nome="", nc_email="", nc_tel="", nc_vaga=None, nc_status=STATUS_ENTREVISTA[0], nc_reg_uf=None)
    for chave in [c for c in ss if str(c).startswith("nc_reg_cid_")]:
        del ss[chave]
    ss.pop("nc_cv_msg", None)
    ss["nc_versao"] = ss.get("nc_versao", 0) + 1  # troca a chave do upload para limpá-lo
    ss["nc_ok"] = novo


def novo_candidato():
    _, meio, _ = st.columns([1, 3, 1])
    ss = st.session_state
    erros = ss.get("nc_erros", {})
    with meio, st.container(border=True):
        st.markdown("##### Cadastrar candidato")
        novo = ss.pop("nc_ok", None)
        if novo:
            st.success(f"Cadastro feito: {novo['nome']}. Código de acesso: **{novo['codigo_acesso']}**")
        st.file_uploader("Currículo (PDF ou Word, opcional)", type=["pdf", "doc", "docx"],
                         key=f"nc_cv_{ss.get('nc_versao', 0)}", on_change=ler_curriculo_novo,
                         help="Ao anexar, nome, e-mail e celular são preenchidos a partir do currículo.")
        tipo_msg, msg_cv = ss.get("nc_cv_msg") or (None, None)
        if msg_cv:
            (st.success if tipo_msg == "ok" else st.info)(msg_cv)
        c1, c2 = st.columns(2)
        c1.text_input("Nome *", key="nc_nome", placeholder="Nome e sobrenome")
        mostrar_erro(c1, erros.get("nc_nome"))
        c2.text_input("E-mail *", key="nc_email", placeholder="nome@email.com",
                      on_change=formatar("nc_email", lambda v: v.strip().lower()))
        mostrar_erro(c2, erros.get("nc_email"))
        campo_celular(c1, "nc_tel", erros.get("nc_tel"))
        c2.selectbox("Vaga / Cargo *", VAGAS, index=None, placeholder="Selecione a vaga", key="nc_vaga")
        mostrar_erro(c2, erros.get("nc_vaga"))
        c1, c2 = st.columns([1, 3])
        campo_regiao(c1, c2, "nc_reg", obrigatorio=True,
                     erros={"uf": erros.get("nc_reg_uf"), "cidade": erros.get("nc_reg_cidade")})
        st.selectbox("Status da entrevista", STATUS_ENTREVISTA, key="nc_status")
        st.file_uploader("Avaliação completa (.md, .pdf ou .docx, opcional)", type=["md", "pdf", "docx"],
                         key=f"nc_av_{ss.get('nc_versao', 0)}")
        st.button("Cadastrar", type="primary", width="stretch", on_click=cadastrar_candidato)


# Planilha de cadastro em lote (prestadores que já atuam e entram direto na Etapa 7 · Início).
COL_ID_LOTE = "ID (não alterar)"
COL_SITUACAO_LOTE = "Situação (só consulta)"
COLUNAS_LOTE = {
    "Nome completo": "nome_completo", "CPF": "cpf", "RG": "rg", "Data de nascimento": "data_nascimento",
    "Tel. pessoal": "telefone", "Tel. corporativo": "telefone_corporativo", "E-mail pessoal": "email",
    "E-mail corporativo": "email_corporativo", "Estado civil": "estado_civil", "CEP": "cep", "UF": "uf",
    "Cidade": "cidade", "Bairro": "bairro", "Endereço (rua)": "logradouro", "Número": "numero",
    "Complemento": "complemento", "CNPJ": "cnpj", "Razão social": "razao_social", "Banco": "banco",
    "Agência": "agencia", "Conta": "conta", "Chave PIX": "chave_pix", "Vaga": "vaga",
    "Região - Cidade": "regiao_cidade", "Região - UF": "regiao_uf",
    "Início da operação": "operacao_iniciada_em",
}


def _cabecalho(txt):
    import unicodedata
    return unicodedata.normalize("NFKD", str(txt)).encode("ascii", "ignore").decode().strip().lower()


def padronizar_colunas_lote(tab):
    """Aceita cabeçalhos com outra grafia (ex.: BANCO, AGENCIA, CHAVE PIX)."""
    oficiais = {_cabecalho(c): c for c in list(COLUNAS_LOTE) + [COL_ID_LOTE, COL_SITUACAO_LOTE]}
    return tab.rename(columns={c: oficiais.get(_cabecalho(c), c) for c in tab.columns})


def _data_lote(v):
    """Aceita 31/12/1990 ou 1990-12-31. Devolve ISO (aaaa-mm-dd) ou ""."""
    v = str(v or "").strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(v, fmt).date().isoformat()
        except ValueError:
            pass
    return ""


CAMPOS_END = ("cep", "uf", "cidade", "bairro", "logradouro", "numero", "complemento")


def ler_linha_lote(linha):
    """Valores da linha da planilha, já normalizados. Célula vazia vira ""."""
    d = {campo: str(linha.get(col, "") or "").strip() for col, campo in COLUNAS_LOTE.items()}
    d = {c: ("" if v.lower() in ("nan", "none", "nat") else v) for c, v in d.items()}
    return {
        "nome_completo": titulo_nome(d["nome_completo"]) if d["nome_completo"] else "",
        "cpf": so_digitos(d["cpf"]), "rg": d["rg"].upper(), "data_nascimento": _data_lote(d["data_nascimento"]),
        "telefone": fmt_tel(d["telefone"]) if d["telefone"] else "",
        "telefone_corporativo": fmt_tel(d["telefone_corporativo"]) if d["telefone_corporativo"] else "",
        "email": d["email"].lower(), "email_corporativo": d["email_corporativo"].lower(),
        "estado_civil": next((e for e in ESTADOS_CIVIS if e.lower().startswith(d["estado_civil"].lower()[:5])), "")
        if d["estado_civil"] else "",
        "cep": so_digitos(d["cep"]), "uf": d["uf"].upper(), "cidade": d["cidade"], "bairro": d["bairro"],
        "logradouro": d["logradouro"], "numero": d["numero"], "complemento": d["complemento"],
        "cnpj": so_digitos(d["cnpj"]), "razao_social": d["razao_social"],
        "banco": d["banco"], "agencia": d["agencia"], "conta": d["conta"], "chave_pix": d["chave_pix"],
        "vaga": d["vaga"] if d["vaga"] in VAGAS else "",
        "regiao_cidade": titulo_nome(d["regiao_cidade"]) if d["regiao_cidade"] else "",
        "regiao_uf": d["regiao_uf"].upper() if d["regiao_uf"].upper() in UFS else "",
        "operacao_iniciada_em": _data_lote(d["operacao_iniciada_em"]),
    }


def dados_cnpj_lote(cnpj, razao, vaga):
    """Consulta o CNPJ na Receita e devolve (campos, avisos) para gravar no cadastro."""
    campos = dict(possui_cnpj=SIM, cnpj=cnpj, razao_social=razao, natureza_juridica="", situacao_cnpj="",
                  is_mei="", regime_tributario="", tem_cnae="", cnae_principal="", cnaes_secundarios="",
                  cnpj_apto="")
    res = consultar_cnpj(cnpj) if cnpj_valido(cnpj) else {"status": "invalido"}
    if res["status"] != "ok":
        campos["fonte_validacao"] = "Cadastro em lote: dados declarados, conferir no cartão"
        return campos, ["CNPJ inválido" if res["status"] == "invalido" else "CNPJ não confirmado na Receita"]
    cnaes = [res["cnae_principal"]] + res["cnaes_secundarios"]
    tem_cnae = CNAE_EXIGIDO in [so_digitos(x).zfill(7) for x in cnaes if x]
    is_mei = bool(res["is_mei"])
    apto, _ = avaliar_regras(is_mei, tem_cnae, res["situacao"], vaga)
    campos.update(razao_social=res["razao_social"] or razao, natureza_juridica=res["natureza_juridica"],
                  situacao_cnpj=res["situacao"], is_mei=SIM if is_mei else "Não",
                  regime_tributario="MEI" if is_mei else "", tem_cnae=SIM if tem_cnae else "Não",
                  cnae_principal=fmt_cnae(res["cnae_principal"]) if res["cnae_principal"] else "",
                  cnaes_secundarios=", ".join(fmt_cnae(x) for x in res["cnaes_secundarios"]),
                  fonte_validacao=f"Automática ({res['fonte']}) no cadastro em lote", cnpj_apto=SIM if apto else "Não")
    return campos, ([] if apto else ["CNPJ fora das regras (MEI, CNAE ou situação)"])


def montar_registro_lote(linha):
    """Converte uma linha da planilha em registro novo, já aprovado e com a operação iniciada.
    O que faltar fica em branco para o RH completar depois. Retorna (registro, avisos)."""
    d = ler_linha_lote(linha)
    avisos = []
    reg = {c: "" for c in COLUNAS}
    reg.update(id=pysecrets.token_hex(4), codigo_acesso=pysecrets.token_hex(3).upper(), criado_em=agora(),
               atualizado_em=agora())
    vaga = d["vaga"] or "Gerente de Negócios"
    reg.update({c: d[c] for c in ("nome_completo", "cpf", "rg", "data_nascimento", "telefone",
                                  "telefone_corporativo", "email", "email_corporativo", "estado_civil",
                                  "banco", "agencia", "conta", "chave_pix", "regiao_cidade", "regiao_uf")})
    reg.update(nome=d["nome_completo"], vaga=vaga, status_entrevista="Aprovado",
               obs_entrevista="Cadastro em lote: prestador que já atuava antes do sistema.",
               status_final=STATUS_ATIVO, form_enviado_em=agora(),
               operacao_iniciada_em=d["operacao_iniciada_em"] or hora_brasilia().date().isoformat())
    end = {c: d[c] for c in CAMPOS_END}
    reg.update(end)
    reg["endereco"] = montar_endereco(end) if any(end.values()) else ""
    if reg["cpf"] and not cpf_valido(reg["cpf"]):
        avisos.append("CPF inválido")
    if d["cnpj"]:
        campos, av = dados_cnpj_lote(d["cnpj"], d["razao_social"], vaga)
        reg.update(campos)
        avisos += av
        # Prestador já atuante: o CNPJ vale como regular; o resultado da consulta fica registrado na fonte.
        reg.update(cnpj_apto=SIM, fonte_validacao=f"{reg['fonte_validacao'].replace('declarados', 'informados')} · "
                                                  "prestador já atuante, CNPJ considerado regular no cadastro em lote")
    else:
        reg["possui_cnpj"] = "Não"
    # Já atua: todas as etapas anteriores ficam concluídas (sem disparar e-mail).
    reg.update(doc_status=DOC_APROVADA, doc_validado_em=agora(), doc_obs="Cadastro em lote: prestador já atuante.",
               contrato_enviado=SIM, contrato_assinado=SIM, contrato_data=f"{reg['operacao_iniciada_em']} 00:00",
               onb_material=SIM, onb_metas=SIM, onb_cultura=SIM, padrinho="N/A (já atuante)",
               data_integracao=reg["operacao_iniciada_em"], **{k: SIM for k in ITENS_ACESSOS})
    return reg, avisos


ROTULO_CAMPO_LOTE = {v: k for k, v in COLUNAS_LOTE.items()}


def mudancas_lote(r, linha, consultar=False):
    """O que a linha da planilha muda num cadastro existente. Célula vazia não apaga nada.
    Retorna (campos, avisos, rótulos dos campos alterados). A Receita só é consultada com consultar=True."""
    d = ler_linha_lote(linha)
    campos, avisos = {}, []
    simples = ("nome_completo", "cpf", "rg", "data_nascimento", "telefone", "telefone_corporativo", "email",
               "email_corporativo", "estado_civil", "vaga", "banco", "agencia", "conta", "chave_pix",
               "regiao_cidade", "regiao_uf")
    for c in simples:
        atual = r[c] or (r["nome"] if c == "nome_completo" else "")  # a planilha mostra o nome quando falta o completo
        if d[c] and d[c] != atual:
            campos[c] = d[c]
    if d["operacao_iniciada_em"] and d["operacao_iniciada_em"] != r["operacao_iniciada_em"][:10]:
        campos["operacao_iniciada_em"] = d["operacao_iniciada_em"]
    end = {c: d[c] or r[c] for c in CAMPOS_END}
    if any(end[c] != r[c] for c in CAMPOS_END):
        campos.update(end)
        campos["endereco"] = montar_endereco(end)
    rotulos = [ROTULO_CAMPO_LOTE[c] for c in campos if c in ROTULO_CAMPO_LOTE and campos[c] != r[c]]
    if d["cnpj"] and (d["cnpj"] != r["cnpj"] or r["possui_cnpj"] != SIM):
        rotulos.append("CNPJ")
        if consultar:
            novos, av = dados_cnpj_lote(d["cnpj"], d["razao_social"] or r["razao_social"], d["vaga"] or r["vaga"])
            campos.update(novos)
            avisos += av
        else:
            campos["cnpj"] = d["cnpj"]
    elif d["razao_social"] and d["razao_social"] != r["razao_social"]:
        campos["razao_social"] = d["razao_social"]
        rotulos.append("Razão social")
    if campos.get("cpf") and not cpf_valido(campos["cpf"]):
        avisos.append("CPF inválido")
    if campos and not r["form_enviado_em"] and (r["cpf"] or campos.get("cpf")):
        campos["form_enviado_em"] = agora()  # libera os dados pessoais na Etapa 2 e no Editar cadastro
    return campos, avisos, rotulos


def planilha_cadastros(df):
    """Todos os cadastros no formato da planilha de lote, para o RH completar e devolver."""
    linhas = []
    for _, r in df.iterrows():
        linhas.append({
            COL_ID_LOTE: r["id"], COL_SITUACAO_LOTE: rotulo_etapa(r),
            "Nome completo": r["nome_completo"] or r["nome"], "CPF": fmt_cpf(r["cpf"]), "RG": r["rg"],
            "Data de nascimento": data_iso_br(r["data_nascimento"]) if r["data_nascimento"] else "",
            "Tel. pessoal": r["telefone"], "Tel. corporativo": r["telefone_corporativo"],
            "E-mail pessoal": r["email"], "E-mail corporativo": r["email_corporativo"],
            "Estado civil": r["estado_civil"], "CEP": fmt_cep(r["cep"]) if r["cep"] else "", "UF": r["uf"],
            "Cidade": r["cidade"], "Bairro": r["bairro"], "Endereço (rua)": r["logradouro"], "Número": r["numero"],
            "Complemento": r["complemento"], "CNPJ": fmt_cnpj(r["cnpj"]) if r["cnpj"] else "",
            "Razão social": r["razao_social"], "Banco": r["banco"], "Agência": r["agencia"], "Conta": r["conta"],
            "Chave PIX": r["chave_pix"], "Vaga": r["vaga"],
            "Região - Cidade": r["regiao_cidade"], "Região - UF": r["regiao_uf"],
            "Início da operação": data_inicio_br(r["operacao_iniciada_em"]) if r["operacao_iniciada_em"] else "",
        })
    tab = pd.DataFrame(linhas, columns=[COL_ID_LOTE, COL_SITUACAO_LOTE] + list(COLUNAS_LOTE))
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        tab.to_excel(w, index=False, sheet_name="Cadastros")
        from openpyxl.styles import Font, PatternFill
        ws = w.sheets["Cadastros"]
        cinza = PatternFill("solid", fgColor="E5E7EB")
        for i, col in enumerate(tab.columns, start=1):
            letra = ws.cell(row=1, column=i).column_letter
            ws.cell(row=1, column=i).font = Font(bold=True)
            ws.column_dimensions[letra].width = 30 if col in ("Nome completo", COL_SITUACAO_LOTE, "Razão social",
                                                                   "E-mail pessoal", "E-mail corporativo") else 16
            if i <= 2:
                for linha in range(1, len(tab) + 2):
                    ws.cell(row=linha, column=i).fill = cinza
        ws.freeze_panes = "D2"
    return buf.getvalue()


def gravar_registros(registros):
    if usa_firestore():
        for reg in registros:
            _gravar_firestore(reg)
        return
    df = carregar()
    salvar(pd.concat([df, pd.DataFrame(registros)], ignore_index=True))


def gravar_atualizacoes(atualizacoes):
    """Grava várias alterações de uma vez, sem disparar o e-mail de mudança de etapa."""
    df = carregar()
    for pid, campos in atualizacoes:
        idx = df.index[df["id"] == pid]
        if len(idx) == 0:
            continue
        for c, v in campos.items():
            df.loc[idx, c] = v
        df.loc[idx, "atualizado_em"] = agora()
        if usa_firestore():
            _gravar_firestore(df.loc[idx[0]].to_dict())
    if not usa_firestore():
        salvar(df)


def importar_lote():
    """Planilha de cadastros: baixa todos para completar e importa de volta (atualiza e cria)."""
    with st.expander("📥 Planilha de cadastros: completar dados e cadastrar em lote"):
        df = carregar()
        st.caption("Baixe a planilha com todos os cadastros, complete o que faltar e inclua as pessoas novas em "
                   "linhas novas, com a coluna ID em branco. Depois envie a planilha de volta aqui. "
                   "Células vazias não apagam nada. Pessoas novas entram como já atuantes: todas as etapas concluídas e "
                   "operação iniciada (Etapa 7 · Início). Nenhum e-mail é enviado.")
        st.download_button("⬇️ Baixar planilha com todos os cadastros", lambda: planilha_cadastros(df),
                           f"cadastros_{hora_brasilia():%Y-%m-%d}.xlsx", on_click="ignore",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        versao = st.session_state.setdefault("lote_versao", 0)
        arq = st.file_uploader("Planilha preenchida (.xlsx ou .csv)", type=["xlsx", "csv"], key=f"lote_arq_{versao}")
        if arq is None:
            return
        try:
            tab = (pd.read_csv(arq, dtype=str, keep_default_na=False) if arq.name.lower().endswith(".csv")
                   else pd.read_excel(arq, dtype=str).fillna(""))
        except Exception as e:
            st.error(f"Não consegui ler a planilha: {e}")
            return
        tab = padronizar_colunas_lote(tab)
        if "Nome completo" not in tab.columns:
            st.error("A planilha precisa ter a coluna **Nome completo** (use a planilha baixada aqui).")
            return
        tab = tab[tab["Nome completo"].astype(str).str.strip() != ""]
        por_id = {r["id"]: r for _, r in df.iterrows()}
        por_cpf = {so_digitos(r["cpf"]): r for _, r in df.iterrows() if so_digitos(r["cpf"])}
        por_email = {r["email"].lower(): r for _, r in df.iterrows() if r["email"]}
        novos, alteracoes, iguais = [], [], 0
        for _, linha in tab.iterrows():
            pid = str(linha.get(COL_ID_LOTE, "") or "").strip()
            r = (por_id.get(pid) if pid else None)
            if r is None:
                r = por_cpf.get(so_digitos(linha.get("CPF", "")))
            if r is None:
                r = por_email.get(str(linha.get("E-mail pessoal", "")).strip().lower())
            if r is None:
                novos.append(linha)
                continue
            _, _, rotulos = mudancas_lote(r, linha)
            if rotulos:
                alteracoes.append((r, linha, rotulos))
            else:
                iguais += 1
        st.write(f"**{len(alteracoes)}** cadastro(s) para completar · **{len(novos)}** pessoa(s) nova(s) · "
                 f"{iguais} sem alteração")
        if alteracoes:
            st.markdown("**Cadastros que serão completados**")
            st.dataframe(pd.DataFrame([{"Nome": r["nome"], "Campos alterados": ", ".join(rot)}
                                       for r, _, rot in alteracoes]), hide_index=True, width="stretch")
            if any("E-mail pessoal" in rot for _, _, rot in alteracoes):
                st.caption("⚠️ Trocar o e-mail pessoal muda o login do prestador no sistema.")
        if novos:
            st.markdown("**Pessoas novas**")
            st.dataframe(pd.DataFrame(novos)[[c for c in COLUNAS_LOTE if c in tab.columns]], hide_index=True,
                         width="stretch")
        total = len(alteracoes) + len(novos)
        if total and st.button(f"✅ Gravar {total} cadastro(s)", type="primary", key="lote_ok"):
            avisos_gerais = []
            with st.spinner("Gravando e consultando os CNPJs na Receita..."):
                atualizacoes = []
                for r, linha, _ in alteracoes:
                    campos, avisos, _ = mudancas_lote(r, linha, consultar=True)
                    atualizacoes.append((r["id"], campos))
                    if avisos:
                        avisos_gerais.append(f"{r['nome']} ({'; '.join(avisos)})")
                gravar_atualizacoes(atualizacoes)
                registros = []
                for linha in novos:
                    reg, avisos = montar_registro_lote(linha)
                    registros.append(reg)
                    if avisos:
                        avisos_gerais.append(f"{reg['nome']} ({'; '.join(avisos)})")
                if registros:
                    gravar_registros(registros)
            st.session_state["lote_versao"] += 1
            avisar(f"{len(alteracoes)} cadastro(s) completado(s) e {len(novos)} novo(s)."
                   + (" Atenção: " + ", ".join(avisos_gerais) + "." if avisos_gerais else ""))
            st.rerun()


def base_completa():
    df = carregar()
    if df.empty:
        st.info("Nenhum candidato cadastrado ainda.")
        importar_lote()
        return
    df["situacao"] = df.apply(rotulo_etapa, axis=1)
    df["cnpj_sit"] = df.apply(
        lambda r: "" if not r["form_enviado_em"] else ("Regular" if not cnpj_pendente(r) else "Pendente"), axis=1)
    st.dataframe(
        df.assign(regiao=df.apply(fmt_regiao, axis=1))[["nome", "codigo_acesso", "vaga", "regiao", "email", "email_corporativo", "telefone", "telefone_corporativo", "status_entrevista", "avaliacao_nota",
            "situacao", "cnpj_sit", "padrinho", "atualizado_em"]]
        .rename(columns={"nome": "Nome", "codigo_acesso": "Código de acesso", "vaga": "Vaga", "regiao": "Região", "email": "E-mail pessoal",
                         "email_corporativo": "E-mail corporativo", "telefone": "Tel. pessoal", "telefone_corporativo": "Tel. corporativo", "status_entrevista": "Entrevista", "avaliacao_nota": "Nota",
                         "situacao": "Situação", "cnpj_sit": "CNPJ", "padrinho": "Padrinho",
                         "atualizado_em": "Atualizado em"}),
        hide_index=True, width="stretch",
    )
    st.download_button("⬇️ Exportar base completa (CSV)", df[COLUNAS].to_csv(index=False).encode("utf-8-sig"),
                       "prestadores.csv", "text/csv")
    importar_lote()


def mostrar_arquivo(valor, rotulo, key):
    if not valor:
        st.caption(f"{rotulo}: não anexado")
    elif valor.startswith(("local:", "gcs:", "fs:")):
        arq = ler_arquivo(valor)
        if arq:
            st.download_button(f"📎 Baixar {rotulo}", arq[1], arq[0], key=key)
        else:
            st.warning(f"{rotulo}: arquivo não encontrado (o servidor pode ter sido reiniciado). Anexe de novo.")
    else:
        st.link_button(f"📎 Abrir {rotulo} no Drive", valor)


def ck(r, campo, rotulo, key):
    # A chave muda a cada salvamento para a caixa refletir o que foi gravado (ex.: marcada ao anexar o contrato).
    return st.checkbox(rotulo, value=r[campo] == SIM, key=f"{key}_{r['id']}_{r['atualizado_em']}")


def sn(v):
    return SIM if v else ""


OPCOES_OK_NA = {"⏳ Pendente": "", "✅ OK": SIM, "➖ N/A": NA}


def ok_na(r, campo, key, ajuda=None):
    """Botões Pendente / OK / N/A do item. Devolve "", "Sim" ou "N/A" (nada marcado também conta como pendente)."""
    atual = next((k for k, v in OPCOES_OK_NA.items() if v == r[campo]), "⏳ Pendente")
    escolha = st.segmented_control(campo, list(OPCOES_OK_NA), default=atual, label_visibility="collapsed",
                                   key=f"{key}_{r['id']}_{r['atualizado_em']}", help=ajuda)
    return OPCOES_OK_NA.get(escolha, "")


def linha_item(rotulo):
    st.markdown(f'<div class="item-ck">{esc(rotulo)}</div>', unsafe_allow_html=True)


def mensagem_acesso(r):
    return (f"Olá, {r['nome'].split(' ')[0]}! Para seguir com o seu onboarding, acesse "
            f"{secret('app_url', 'https://ehsonboard.streamlit.app')} e entre com:\n"
            f"Código de acesso: {r['codigo_acesso']}\nE-mail: {r['email']}")


# ---------------------------------------------------------------------------
# Ficha do prestador: uma aba por etapa
# ---------------------------------------------------------------------------
def situacao_ficha(r):
    if r["status_final"] == STATUS_ATIVO:
        return f"✅ {STATUS_ATIVO} desde {data_inicio_br(r['operacao_iniciada_em'])}"
    if r["status_entrevista"] != "Aprovado":
        return f"Entrevista: {r['status_entrevista']}"
    feitas = etapas_concluidas(r)
    pend = [NOMES_CURTOS[k] for k, ok in feitas.items() if not ok]
    txt = f"{sum(feitas.values())} de {len(feitas)} etapas de onboarding concluídas"
    return txt + (" · falta: " + ", ".join(pend) if pend else " · pronto para iniciar")


ABA_RESUMO = "📋 Resumo"
ABA_ANEXOS = "📎 Anexos"
ABAS_FICHA = ["1 · Triagem / Entrevista", "2 · Validação de Documentos", "3 · Formalização / CNPJ", "4 · Contrato",
              "5 · Acessos e materiais", "6 · Integração", "7 · Início"]
# status: (ícone, cor da borda, cor de fundo, legenda)
CORES_STATUS = {
    "ok": ("✅", "#16A34A", "#ECFDF3", "Concluída"),
    "andamento": ("🟡", "#D97706", "#FFFBEB", "Em andamento"),
    "erro": ("🔴", "#DC2626", "#FEF2F2", "Reprovada / precisa de ajuste"),
    "todo": ("⚪", "#D1D5DB", "#FFFFFF", "Não iniciada"),
}


def status_etapas(r):
    """Status visual de cada etapa da ficha: ok | andamento | erro | todo."""
    feitas = etapas_concluidas(r)
    form = bool(r["form_enviado_em"])
    st1 = {"Aprovado": "ok", "Reprovado": "erro", "Candidato Desistiu": "erro", "Sem Resposta": "erro"}.get(r["status_entrevista"], "andamento")
    # Etapa 2: validação de documentos pelo RH (com o check do TJ)
    if r["doc_status"] == DOC_APROVADA:
        st2 = "ok"
    elif r["doc_status"] == "Reprovada":
        st2 = "erro"
    else:
        st2 = "andamento" if form or r["tj_check"] or r["ac_check"] or r["doc_status"] == DOC_APROVADA_PEND else "todo"
    # Etapa 3: formulário do candidato com dados e CNPJ
    if feitas[3]:
        st3 = "ok"
    elif form and r["possui_cnpj"] == SIM and r["cnpj_apto"] != SIM and not cnpj_declarado(r):
        st3 = "erro"  # CNPJ fora das regras (MEI, CNAE ou situação)
    else:
        st3 = "andamento" if form else "todo"
    st4 = "ok" if feitas[4] else ("andamento" if r["contrato_enviado"] == SIM else "todo")
    ti = [resolvido(r[k]) for k in ITENS_ACESSOS]
    st5 = "ok" if all(ti) else ("andamento" if any(ti) else "todo")
    onb = [resolvido(r[k]) for k in ("onb_material", "onb_metas", "onb_cultura")] + [bool(r["padrinho"])]
    st6 = "ok" if all(onb) else ("andamento" if any(onb) else "todo")
    if r["status_final"] == STATUS_ATIVO:
        st7 = "ok"
    else:
        st7 = "andamento" if r["status_entrevista"] == "Aprovado" and all(feitas.values()) else "todo"
    return [st1, st2, st3, st4, st5, st6, st7]


def rotulos_abas(r):
    return [f"{CORES_STATUS[s][0]} {nome}" for s, nome in zip(status_etapas(r), ABAS_FICHA)]


def css_abas(r):
    regras = []
    for i, s in enumerate(status_etapas(r), start=1):
        _, borda, fundo, _ = CORES_STATUS[s]
        sel = f'.st-key-ficha_abas [data-testid="stTab"]:nth-of-type({i + 1})'
        regras.append(f"{sel} {{background: {fundo}; border-color: {borda}; box-shadow: inset 0 -3px 0 {borda};}}")
        regras.append(f'{sel}[aria-selected="true"] {{background: #4F46E5; border-color: {borda}; '
                      f"box-shadow: inset 0 -4px 0 {borda};}}")
    legenda = " · ".join(f"{ic} {txt}" for ic, _, _, txt in CORES_STATUS.values())
    return f"<style>{' '.join(regras)}</style>", legenda


def ir_para_proxima(pid, atual, avancar=None):
    """Depois de salvar, abre a próxima etapa pendente, ou volta ao quadro quando o candidato não está
    aprovado, já está ativo ou não sobrou nada.

    atual é o índice da aba (0 a 6). Por padrão só avança se a etapa atual ficou concluída;
    avancar=True força o avanço, avancar=False mantém na mesma aba.
    """
    r = buscar(pid)
    status = status_etapas(r)
    if avancar is None:
        avancar = status[atual] == "ok"
    if not avancar:
        st.session_state["ficha_ir"] = atual
        return ""
    if r["status_final"] == STATUS_ATIVO or r["status_entrevista"] != "Aprovado":
        st.session_state.pop("ficha", None)
        return " De volta ao quadro."
    ordem = list(range(atual + 1, 6)) + list(range(1, atual))  # etapas 2 a 6, a partir da seguinte
    for i in ordem:
        if status[i] != "ok":
            st.session_state["ficha_ir"] = i
            return f" Próxima: {ABAS_FICHA[i]}."
    st.session_state["ficha_ir"] = 6
    return f" Tudo pronto: {ABAS_FICHA[6]}."


def _fechar_exclusao():
    st.session_state.pop("excluir_aberto", None)


@st.dialog("Excluir candidato", on_dismiss=_fechar_exclusao)
def dialogo_excluir(r):
    st.markdown(f"Isto apaga **{esc(r['nome'])}** e todos os anexos (currículo, cartão CNPJ, contrato etc.). "
                "**Não dá para desfazer.**")
    confirma = st.text_input("Para confirmar, digite EXCLUIR", key=f"conf_excluir_{r['id']}")
    c1, c2 = st.columns(2)
    if c1.button("Cancelar", width="stretch"):
        _fechar_exclusao()
        st.rerun()
    if c2.button("🗑️ Excluir", type="primary", width="stretch", disabled=confirma.strip().upper() != "EXCLUIR"):
        excluir(r["id"])
        _fechar_exclusao()
        st.session_state.pop("ficha", None)
        avisar(f"{r['nome']} foi excluído.", "🗑️")
        st.rerun()


def _fechar_edicao():
    st.session_state.pop("editar_aberto", None)


@st.dialog("Editar cadastro", width="large", on_dismiss=_fechar_edicao)
def dialogo_editar(r):
    pid = r["id"]
    erros = st.session_state.get(f"ed_erros_{pid}", {})
    nome = st.text_input("Nome *", r["nome"], key=f"ed_nome_{pid}")
    mostrar_erro(st, erros.get("nome"))
    c_em1, c_em2 = st.columns(2)
    email = c_em1.text_input("E-mail pessoal *", r["email"], key=f"ed_email_{pid}",
                             help="É com este e-mail e o código de acesso que o candidato entra no sistema.")
    mostrar_erro(c_em1, erros.get("email"))
    email_corp = c_em2.text_input("E-mail corporativo", r["email_corporativo"], key=f"ed_emailc_{pid}",
                                  help="Usado no envio do resumo de comissionamento (Pagamentos).")
    mostrar_erro(c_em2, erros.get("emailc"))
    c_tel1, c_tel2 = st.columns(2)
    tel = c_tel1.text_input("Telefone pessoal *", fmt_tel(r["telefone"]), key=f"ed_tel_{pid}",
                            placeholder="(31) 99999-9999")
    mostrar_erro(c_tel1, erros.get("tel"))
    tel_corp = c_tel2.text_input("Telefone corporativo", fmt_tel(r["telefone_corporativo"]), key=f"ed_telc_{pid}",
                                 placeholder="(31) 99999-9999")
    mostrar_erro(c_tel2, erros.get("telc"))
    opcoes_vaga = VAGAS + ([r["vaga"]] if r["vaga"] and r["vaga"] not in VAGAS else [])
    vaga = st.selectbox("Vaga / Cargo *", opcoes_vaga,
                        index=opcoes_vaga.index(r["vaga"]) if r["vaga"] in opcoes_vaga else 0, key=f"ed_vaga_{pid}")
    c_r1, c_r2 = st.columns([1, 3])
    reg_uf, reg_cidade = campo_regiao(c_r1, c_r2, f"ed_reg_{pid}", r["regiao_uf"], r["regiao_cidade"])
    if email.strip().lower() != r["email"]:
        st.caption("⚠️ Ao trocar o e-mail, avise o candidato: ele passa a entrar com o e-mail novo.")
    pessoais = {}
    if r["form_enviado_em"]:
        pessoais = campos_pessoais_edicao(r, erros)
    else:
        st.caption("Os dados pessoais (CPF, RG, endereço...) aparecem aqui depois que o candidato enviar o formulário.")
    st.markdown("##### Dados bancários")
    b1, b2, b3, b4 = st.columns([1.2, 0.8, 1, 1.6])
    bancarios = {
        "banco": b1.text_input("Banco", r["banco"], key=f"ed_banco_{pid}"),
        "agencia": b2.text_input("Agência", r["agencia"], key=f"ed_agencia_{pid}"),
        "conta": b3.text_input("Conta", r["conta"], key=f"ed_conta_{pid}"),
        "chave_pix": b4.text_input("Chave PIX", r["chave_pix"], key=f"ed_pix_{pid}"),
    }
    c1, c2 = st.columns(2)
    if c1.button("Cancelar", width="stretch", key=f"ed_cancelar_{pid}"):
        _fechar_edicao()
        st.rerun()
    if c2.button("💾 Salvar", type="primary", width="stretch", key=f"ed_salvar_{pid}"):
        novos_erros = {c: m for c, m in {"nome": erro_nome(nome, completo=False), "email": erro_email(email),
                                          "tel": erro_tel(tel),
                                          "telc": erro_tel_corporativo(tel_corp),
                                          "emailc": erro_email(email_corp) if email_corp.strip() else ""}.items() if m}
        if pessoais:
            end = pessoais["end"]
            novos_erros.update({c: m for c, m in {
                "p_nome": erro_nome(pessoais["nome_completo"]), "p_cpf": erro_cpf(pessoais["cpf"]),
                "p_rg": erro_rg(pessoais["rg"]), "p_nasc": erro_nascimento(pessoais["nasc"]),
                "cep": erro_cep(end["cep"]), "uf": "" if end["uf"] else "Selecione o estado.",
                "cidade": erro_texto(end["cidade"]), "bairro": erro_texto(end["bairro"]),
                "logradouro": erro_texto(end["logradouro"], 3), "numero": erro_numero(end["numero"]),
            }.items() if m})
        st.session_state[f"ed_erros_{pid}"] = novos_erros
        if novos_erros:
            st.rerun()
        campos = {"nome": titulo_nome(nome), "email": email.strip().lower(), "telefone": fmt_tel(tel),
                  "telefone_corporativo": fmt_tel(tel_corp) if tel_corp.strip() else "", "vaga": vaga,
                  "email_corporativo": email_corp.strip().lower(),
                  "regiao_cidade": reg_cidade, "regiao_uf": reg_uf,
                  **{c: v.strip() for c, v in bancarios.items()}}
        if pessoais:
            end = pessoais["end"]
            campos.update(nome_completo=titulo_nome(pessoais["nome_completo"]), cpf=so_digitos(pessoais["cpf"]),
                          rg=pessoais["rg"].strip().upper(), data_nascimento=pessoais["nasc"].isoformat(),
                          estado_civil=pessoais["estado_civil"], endereco=montar_endereco(end), **end)
        mudou = {c: v for c, v in campos.items() if v != r[c]}
        if mudou:
            atualizar(pid, **mudou)
        _fechar_edicao()
        avisar("Cadastro atualizado." if mudou else "Nada foi alterado.")
        st.rerun()


def data_iso_br(v):
    try:
        return date.fromisoformat(v).strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        return v


def campos_pessoais_edicao(r, erros):
    """Dados pessoais que o candidato enviou na Etapa 3, para o RH corrigir no Editar cadastro."""
    pid = r["id"]

    def k(nome):
        return f"edp_{nome}_{pid}"

    st.markdown("##### Dados pessoais")
    for c, v in {"nome": r["nome_completo"], "cpf": fmt_cpf(r["cpf"]), "rg": r["rg"]}.items():
        st.session_state.setdefault(k(c), v)
    c1, c2 = st.columns(2)
    nome_completo = c1.text_input("Nome completo *", key=k("nome"))
    mostrar_erro(c1, erros.get("p_nome"))
    cpf = c2.text_input("CPF *", key=k("cpf"), placeholder="000.000.000-00", on_change=formatar(k("cpf"), fmt_cpf))
    mostrar_erro(c2, erros.get("p_cpf"))
    c1, c2, c3 = st.columns(3)
    rg = c1.text_input("RG *", key=k("rg"))
    mostrar_erro(c1, erros.get("p_rg"))
    try:
        dn = date.fromisoformat(r["data_nascimento"]) if r["data_nascimento"] else date(1990, 1, 1)
    except ValueError:
        dn = date(1990, 1, 1)
    nasc = c2.date_input("Data de nascimento *", dn, min_value=date(1940, 1, 1), max_value=date.today(),
                         format="DD/MM/YYYY", key=k("nasc"))
    mostrar_erro(c2, erros.get("p_nasc"))
    ec_idx = ESTADOS_CIVIS.index(r["estado_civil"]) if r["estado_civil"] in ESTADOS_CIVIS else 0
    estado_civil = c3.selectbox("Estado civil *", ESTADOS_CIVIS, index=ec_idx, key=k("ec"))
    end = campos_endereco(r, k, erros)
    return {"nome_completo": nome_completo, "cpf": cpf, "rg": rg, "nasc": nasc, "estado_civil": estado_civil,
            "end": end}


def ficha_prestador(r):
    c1, _, c2, c3 = st.columns([1, 2.4, 1, 1])
    if c1.button("← Voltar ao quadro"):
        st.session_state.pop("ficha", None)
        st.rerun()
    if c2.button("✏️ Editar cadastro", key=f"editar_{r['id']}", width="stretch"):
        st.session_state["editar_aberto"] = r["id"]
        st.session_state.pop(f"ed_erros_{r['id']}", None)
        for chave in [c for c in st.session_state if str(c).startswith("edp_")]:  # abre com o que está gravado
            del st.session_state[chave]
    if c3.button("🗑️ Excluir candidato", type="tertiary", key=f"excluir_{r['id']}", width="stretch"):
        st.session_state["excluir_aberto"] = r["id"]
    if st.session_state.get("excluir_aberto") == r["id"]:  # mantém a confirmação aberta entre reruns
        dialogo_excluir(r)
    elif st.session_state.get("editar_aberto") == r["id"]:
        dialogo_editar(r)
    html(f'<div class="hero"><h2>{esc(r["nome"])}</h2>'
         f'<p>{esc(r["vaga"])} · 📍 Região {esc(fmt_regiao(r)) or "—"} · '
         f'Código de acesso <code>{esc(r["codigo_acesso"])}</code></p>'
         f'<p>✉️ Pessoal {esc(r["email"])} · 📧 Corporativo {esc(r["email_corporativo"]) or "—"} · '
         f'📱 Pessoal {esc(r["telefone"]) or "—"} · 🏢 Corporativo {esc(r["telefone_corporativo"]) or "—"}</p>'
         f'<p><b>{situacao_ficha(r)}</b></p></div>')

    rotulos = [ABA_RESUMO] + rotulos_abas(r) + [ABA_ANEXOS]
    # A aba aberta é guardada pela posição, porque o ícone do rótulo muda quando o status muda.
    # Posição 0 é o resumo; a etapa N (índice N-1 em ABAS_FICHA) fica na posição N.
    if st.session_state.get("ficha_abas_de") != r["id"]:  # ficha recém-aberta: começa no resumo
        idx = 0
    else:
        atual = st.session_state.get("ficha_abas") or ABA_RESUMO
        idx = len(rotulos) - 1 if atual == ABA_ANEXOS else next(
            (i + 1 for i, nome in enumerate(ABAS_FICHA) if atual.endswith(nome)), 0)
    if "ficha_ir" in st.session_state:
        idx = st.session_state.pop("ficha_ir") + 1
    st.session_state["ficha_abas_de"] = r["id"]
    st.session_state["ficha_abas"] = rotulos[idx]
    estilo, legenda = css_abas(r)
    html(estilo)
    st.caption(legenda)
    abas = st.tabs(rotulos, key="ficha_abas", on_change="rerun")
    with abas[0]:
        aba_resumo(r)
    with abas[1]:
        aba_entrevista(r)
    with abas[2]:
        aba_documentos(r)
    with abas[3]:
        aba_formalizacao(r)
    with abas[4]:
        aba_contrato(r)
    with abas[5]:
        aba_acessos(r)
    with abas[6]:
        aba_integracao(r)
    with abas[7]:
        aba_inicio(r)
    with abas[8]:
        aba_anexos(r)


# Todos os anexos do processo: (campo, documento, etapa onde é enviado)
ANEXOS_PROCESSO = [
    ("curriculo", "Currículo", ABAS_FICHA[0]),
    ("avaliacao", "Avaliação completa", ABAS_FICHA[0]),
    ("tj_arquivo", "Check de processos no TJ", ABAS_FICHA[1]),
    ("ac_arquivo", "Antecedentes criminais", ABAS_FICHA[1]),
    ("doc_identidade", "CNH ou RG com CPF", ABAS_FICHA[2]),
    ("comprovante_residencia", "Comprovante de residência", ABAS_FICHA[2]),
    ("cartao_cnpj", "Cartão CNPJ", ABAS_FICHA[2]),
    ("contrato_arquivo", "Contrato assinado", ABAS_FICHA[3]),
]


# Prefixo do arquivo guardado, por campo (o mesmo usado quando o anexo entra pela etapa)
PREFIXO_ANEXO = {"curriculo": "cv", "avaliacao": "avaliacao", "doc_identidade": "doc", "comprovante_residencia": "res",
                 "cartao_cnpj": "", "tj_arquivo": "tj", "ac_arquivo": "ac", "contrato_arquivo": "contrato"}


def outros_anexos(r):
    try:
        return json.loads(r["outros_anexos"]) if r["outros_anexos"] else []
    except ValueError:
        return []


def nome_anexo(r, valor):
    """Nome original do arquivo, sem o prefixo de armazenamento e o id do prestador."""
    nome = valor.split(":", 1)[1] if valor.startswith(("local:", "gcs:", "fs:")) else valor
    nome = nome.rsplit("/", 1)[-1]
    for prefixo in (f"{r['id']}_cv_", f"{r['id']}_avaliacao_", f"{r['id']}_extra_", f"{r['id']}_tj_", f"{r['id']}_ac_", f"{r['id']}_doc_", f"{r['id']}_res_", f"{r['id']}_contrato_", f"{r['id']}_"):
        if nome.startswith(prefixo):
            return nome[len(prefixo):]
    return nome


def baixar_anexo(col, r, valor, nome, key):
    if valor.startswith(("local:", "gcs:", "fs:")):
        col.download_button("⬇️ Baixar", lambda v=valor: (ler_arquivo(v) or ("", b""))[1], nome,
                            key=key, width="stretch", on_click="ignore")
    else:
        col.link_button("Abrir", valor, width="stretch")


def aba_anexos(r):
    """Todos os arquivos do processo num lugar só. O RH também anexa ou substitui por aqui
    (documento que chegou por fora do sistema) e inclui outros arquivos avulsos."""
    pid = r["id"]
    chave_versao = f"anx_versao_{pid}"  # muda a cada envio para limpar os campos (atualizado_em só tem minutos)
    versao = st.session_state.setdefault(chave_versao, 0)
    anexados = [(c, doc, etapa) for c, doc, etapa in ANEXOS_PROCESSO if r[c]]
    extras = outros_anexos(r)
    st.caption(f"{len(anexados)} de {len(ANEXOS_PROCESSO)} documentos anexados"
               + (f" e {len(extras)} outro(s)" if extras else "") + ". "
               "O RH pode anexar ou substituir qualquer documento por aqui.")
    for campo, doc, etapa in ANEXOS_PROCESSO:
        valor = r[campo]
        with st.container(border=True):
            c1, c2, c3, c4 = st.columns([2, 2.2, 1.1, 1.1], vertical_alignment="center")
            c1.markdown(f"**{'📄' if valor else '▫️'} {doc}**")
            c1.caption(etapa)
            if not valor:
                c2.caption("Não anexado")
            else:
                nome = nome_anexo(r, valor)
                c2.markdown(f"`{nome}`" if valor.startswith(("local:", "gcs:", "fs:")) else "Arquivo no Google Drive")
                baixar_anexo(c3, r, valor, nome, f"anx_{campo}_{pid}")
            with c4.popover("🔄 Substituir" if valor else "📤 Anexar", width="stretch"):
                arq = st.file_uploader(doc, type=["pdf", "png", "jpg", "jpeg", "docx", "md"],
                                       key=f"anx_up_{campo}_{pid}_{versao}")
                if st.button("Salvar", key=f"anx_salvar_{campo}_{pid}", type="primary", disabled=arq is None):
                    prefixo = f"{pid}_{PREFIXO_ANEXO[campo]}" if PREFIXO_ANEXO[campo] else pid
                    novo = guardar_arquivo(prefixo, arq)
                    atualizar(pid, **{campo: novo})
                    if valor and valor != novo:  # mesmo nome de arquivo já foi sobrescrito
                        apagar_anexo(valor)
                    st.session_state[chave_versao] += 1
                    avisar(f"{doc} anexado pelo RH.")
                    st.rerun()

    st.markdown("##### Outros documentos")
    st.caption("Arquivos que chegaram por fora do sistema e não se encaixam acima (ex.: certidões extras, "
               "declarações, comprovantes).")
    for i, extra in enumerate(extras):
        with st.container(border=True):
            c1, c2, c3, c4 = st.columns([2, 2.2, 1.1, 1.1], vertical_alignment="center")
            c1.markdown(f"**📎 {extra['descricao']}**")
            c1.caption(f"Anexado pelo RH em {data_br(extra.get('em', ''))}")
            nome = nome_anexo(r, extra["valor"])
            c2.markdown(f"`{nome}`")
            baixar_anexo(c3, r, extra["valor"], nome, f"anx_extra_{i}_{pid}")
            if c4.button("🗑️ Remover", key=f"anx_extra_del_{i}_{pid}", width="stretch"):
                restantes = [e for j, e in enumerate(extras) if j != i]
                atualizar(pid, outros_anexos=json.dumps(restantes, ensure_ascii=False))
                apagar_anexo(extra["valor"])
                avisar(f"{extra['descricao']} removido.", "🗑️")
                st.rerun()
    with st.container(border=True):
        c1, c2 = st.columns([2, 3])
        descricao = c1.text_input("Descrição do documento", key=f"anx_extra_desc_{pid}_{versao}",
                                  placeholder="Ex.: Certidão negativa estadual")
        arq = c2.file_uploader("Arquivo", type=["pdf", "png", "jpg", "jpeg", "docx", "md", "xlsx"],
                               key=f"anx_extra_up_{pid}_{versao}")
        if st.button("📤 Adicionar documento", key=f"anx_extra_add_{pid}", disabled=arq is None):
            if not descricao.strip():
                st.error("Descreva o documento.")
            else:
                novo = {"descricao": descricao.strip(), "valor": guardar_arquivo(f"{pid}_extra", arq), "em": agora()}
                atualizar(pid, outros_anexos=json.dumps(extras + [novo], ensure_ascii=False))
                st.session_state[chave_versao] += 1
                avisar(f"{novo['descricao']} adicionado.")
                st.rerun()

    locais = [(doc, r[c]) for c, doc, _ in anexados if r[c].startswith(("local:", "gcs:", "fs:"))]
    locais += [(e["descricao"], e["valor"]) for e in extras if e["valor"].startswith(("local:", "gcs:", "fs:"))]
    if len(locais) > 1:
        def zip_todos():
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for doc, valor in locais:
                    arq = ler_arquivo(valor)
                    if arq:
                        z.writestr(f"{doc} - {nome_anexo(r, valor)}", arq[1])
            return buf.getvalue()
        nome_zip = re.sub(r"[^a-z0-9]+", "_", _sem_acento(r["nome"])).strip("_") or "prestador"
        st.download_button("⬇️ Baixar todos (.zip)", zip_todos, f"anexos_{nome_zip}.zip", type="primary",
                           key=f"anx_zip_{pid}", on_click="ignore")


def checklist_etapas(r):
    """Itens de cada etapa para o resumo: (concluído, item, detalhe)."""
    def arq(v):
        return "anexado" if v else ""
    def det(v, txt=""):
        return "N/A (não elegível)" if v == NA else txt
    acessos = [("ti_email", "E-mail corporativo"), ("ti_looker", "Looker"), ("ti_propostas", "Sistema de propostas")]
    equipamentos = [("mat_computador", "Computador corporativo"), ("mat_celular", "Celular corporativo"),
                    ("mat_uniforme", "Uniforme")]
    materiais = [("onb_material", "Material de onboarding"), ("onb_metas", "Metas e comissionamento"),
                 ("onb_cultura", "Cultura e código de conduta")]
    cnpj_txt = fmt_cnpj(r["cnpj"]) if r["possui_cnpj"] == SIM else ("não possui" if r["possui_cnpj"] == "Não" else "")
    return [
        [(r["status_entrevista"] == "Aprovado", "Entrevista aprovada", r["status_entrevista"]),
         (bool(r["curriculo"]), "Currículo", arq(r["curriculo"])),
         (bool(r["avaliacao_nota"]), "Avaliação de perfil", f"nota {r['avaliacao_nota']}" if r["avaliacao_nota"] else "")],
        [(bool(r["tj_check"]), "Check de processos no TJ", r["tj_check"] or "Pendente"),
         (bool(r["tj_arquivo"]), "PDF da consulta no TJ", arq(r["tj_arquivo"])),
         (bool(r["ac_check"]), "Antecedentes criminais", r["ac_check"] or "Pendente"),
         (bool(r["ac_arquivo"]), "Certidão de antecedentes criminais", arq(r["ac_arquivo"])),
         (r["doc_status"] in DOCS_LIBERADAS, "Documentação conferida pelo RH", r["doc_status"] or "Pendente"),
         (r["doc_status"] == DOC_APROVADA, "Aprovação definitiva", r["doc_obs"])],
        [(bool(r["form_enviado_em"]), "Formulário enviado", data_br(r["form_enviado_em"])),
         (bool(r["cpf"]) and bool(r["endereco"]), "Dados pessoais e endereço", r["cidade"] and f"{r['cidade']}/{r['uf']}"),
         (bool(r["doc_identidade"]), "CNH ou RG com CPF", arq(r["doc_identidade"])),
         (bool(r["comprovante_residencia"]), "Comprovante de residência", arq(r["comprovante_residencia"])),
         (r["possui_cnpj"] == SIM, "CNPJ", cnpj_txt),
         (r["possui_cnpj"] == SIM and not cnpj_pendente(r), "CNPJ dentro das regras",
          (r["regime_tributario"] or "MEI: " + (r["is_mei"] or "—")) + f" · CNAE {fmt_cnae(CNAE_EXIGIDO)}: " + (r["tem_cnae"] or "—")
          if r["possui_cnpj"] == SIM else ""),
         (bool(r["cartao_cnpj"]), "Cartão CNPJ", arq(r["cartao_cnpj"]))],
        [(r["contrato_enviado"] == SIM, "Contrato enviado", ""),
         (r["contrato_assinado"] == SIM, "Contrato assinado", data_br(r["contrato_data"])),
         (bool(r["contrato_arquivo"]), "Contrato assinado anexado", arq(r["contrato_arquivo"]))],
        [(resolvido(r[c]), nome, det(r[c], r[f"{c}_usuario"])) for c, nome in acessos]
        + [(resolvido(r[c]), nome, det(r[c], "entregue" if r[c] == SIM else "")) for c, nome in equipamentos],
        [(resolvido(r[c]), nome, det(r[c], "apresentado" if r[c] == SIM else "")) for c, nome in materiais]
        + [(bool(r["data_integracao"]), "Reunião de integração",
            date.fromisoformat(r["data_integracao"]).strftime("%d/%m/%Y") if r["data_integracao"] else ""),
           (bool(r["padrinho"]), "Padrinho", r["padrinho"])],
        [(r["status_final"] == STATUS_ATIVO, STATUS_ATIVO, data_inicio_br(r["operacao_iniciada_em"]))],
    ]


def onepage_html(r):
    """Resumo do candidato em uma página, com estilos inline para colar ou anexar em e-mail."""
    status = status_etapas(r)
    itens = checklist_etapas(r)
    feitos = sum(ok for etapa in itens for ok, _, _ in etapa)
    total = sum(len(etapa) for etapa in itens)
    etapas_ok = sum(s == "ok" for s in status)
    pct = round(100 * feitos / total)
    fonte = "font-family:Arial,Helvetica,sans-serif;"
    reprovado = r["status_entrevista"] in STATUS_ENCERRADOS  # processo encerrado: resumo só com a entrevista
    motivo = r["status_entrevista"]
    blocos = []
    etapas = list(zip(ABAS_FICHA, status, itens))
    for nome, s, lista in (etapas[:1] if reprovado else etapas):
        icone, borda, fundo, legenda = CORES_STATUS[s]
        if reprovado:
            legenda = motivo
        linhas = "".join(
            f'<tr><td style="width:26px;padding:5px 0;vertical-align:top;font-size:15px">{"➖" if det.startswith("N/A") else "✅" if ok else "⬜"}</td>'
            f'<td style="padding:5px 0;font-size:14px;color:{"#111827" if ok else "#6B7280"}">{esc(item)}</td>'
            f'<td style="padding:5px 0;font-size:13px;color:#6B7280;text-align:right">{esc(det)}</td></tr>'
            for ok, item, det in lista)
        blocos.append(
            f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;margin:0 0 12px;'
            f'border:1px solid {borda};border-left:6px solid {borda};border-radius:8px">'
            f'<tr><td style="background:{fundo};padding:10px 14px"><table width="100%" cellpadding="0" '
            f'cellspacing="0"><tr><td style="font-size:15px;font-weight:bold;color:#111827">{icone} {esc(nome)}</td>'
            f'<td style="font-size:12px;color:#374151;text-align:right;white-space:nowrap">{legenda}</td></tr>'
            f"</table></td></tr>"
            f'<tr><td style="padding:4px 14px 8px"><table width="100%" cellpadding="0" cellspacing="0">{linhas}'
            f"</table></td></tr></table>")
    dados = [("Vaga", r["vaga"]), ("Região", fmt_regiao(r) or "—"), ("E-mail", r["email"])]
    if r["email_corporativo"]:
        dados.append(("E-mail corporativo", r["email_corporativo"]))
    dados.append(("Tel. pessoal", r["telefone"]))
    if r["telefone_corporativo"]:
        dados.append(("Tel. corporativo", r["telefone_corporativo"]))
    dados += [("Código de acesso", r["codigo_acesso"]),
              ("Situação", motivo if reprovado else r["status_final"] or "Em onboarding")]
    if reprovado:
        texto_fim = ("candidato(a) desistiu do processo" if motivo == "Candidato Desistiu"
                     else "candidato(a) sem resposta ao contato do RH" if motivo == "Sem Resposta"
                     else "candidato(a) reprovado(a) na triagem/entrevista")
        progresso = (f'<div style="font-size:14px;color:#991B1B"><b>Processo encerrado: {texto_fim}.</b></div>')
    else:
        progresso = (
            f'<div style="font-size:14px;color:#111827"><b>{etapas_ok} de 7 etapas concluídas</b> · '
            f"{feitos} de {total} itens do checklist ({pct}%)</div>"
            f'<div style="background:#E5E7EB;height:8px;border-radius:4px;margin:8px 0 6px">'
            f'<div style="background:#16A34A;height:8px;width:{pct}%;border-radius:4px"></div></div>'
            f'<div style="font-size:12px;color:#6B7280">'
            + " · ".join(f"{ic} {txt}" for ic, _, _, txt in CORES_STATUS.values()) + "</div>")
    cab = "".join(f'<td style="padding:0 18px 0 0;font-size:12px;color:#E0E7FF">{esc(k)}<br>'
                  f'<b style="font-size:14px;color:#fff">{esc(v) or "—"}</b></td>' for k, v in dados)
    return (
        f'<div style="{fonte}background:#F3F4F6;padding:20px 0">'
        f'<table width="680" align="center" cellpadding="0" cellspacing="0" style="max-width:680px;width:100%;'
        f'background:#fff;border-radius:12px;border-collapse:separate">'
        f'<tr><td style="background:#4F46E5;padding:22px 24px;border-radius:12px 12px 0 0">'
        f'<div style="font-size:12px;color:#C7D2FE;letter-spacing:.06em">RESUMO DE ONBOARDING</div>'
        f'<div style="font-size:24px;font-weight:bold;color:#fff;margin:4px 0 14px">{esc(r["nome"])}</div>'
        f'<table cellpadding="0" cellspacing="0"><tr>{cab}</tr></table></td></tr>'
        f'<tr><td style="padding:18px 24px 6px">{progresso}</td></tr>'
        f'<tr><td style="padding:12px 24px 8px">{"".join(blocos)}</td></tr>'
        f'<tr><td style="padding:4px 24px 20px;font-size:11px;color:#9CA3AF">'
        f"Gerado em {hora_brasilia().strftime('%d/%m/%Y às %H:%M')} pelo sistema de Onboarding de Prestadores."
        f"</td></tr></table></div>"
    )


def aba_resumo(r):
    pagina = onepage_html(r)
    c1, c2 = st.columns([1, 2], vertical_alignment="center")
    arquivo = (f'<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><title>Resumo · {esc(r["nome"])}'
               f"</title></head><body style=\"margin:0\">{pagina}</body></html>")
    c1.download_button("📧 Baixar one page para e-mail", arquivo.encode("utf-8"),
                       f"resumo_{slug(r['nome'])}.html", "text/html", key=f"dl_resumo_{r['id']}", type="primary")
    c2.caption("Abra o arquivo no navegador, selecione tudo (Ctrl+A), copie e cole no corpo do e-mail. "
               "Também dá para anexar o arquivo ou salvar como PDF (Ctrl+P).")
    st.html(pagina)


def aba_entrevista(r):
    c0, c1, c2 = st.columns([1, 1, 2])
    opcoes_vaga = VAGAS + ([r["vaga"]] if r["vaga"] and r["vaga"] not in VAGAS else [])
    nova_vaga = c0.selectbox("Vaga / Cargo", opcoes_vaga, index=opcoes_vaga.index(r["vaga"]) if r["vaga"] else 0,
                             key=f"vaga_{r['id']}")
    novo_status = c1.selectbox("Status da entrevista", STATUS_ENTREVISTA,
                               index=STATUS_ENTREVISTA.index(r["status_entrevista"])
                               if r["status_entrevista"] in STATUS_ENTREVISTA else 0, key=f"st_{r['id']}")
    obs = c2.text_input("Observações da entrevista", r["obs_entrevista"], key=f"obs_{r['id']}")
    if st.button("Salvar", key=f"salva_st_{r['id']}", type="primary"):
        atualizar(r["id"], vaga=nova_vaga, status_entrevista=novo_status, obs_entrevista=obs)
        avisar("Dados da entrevista salvos." + ir_para_proxima(r["id"], 0, True))
        st.rerun()

    st.markdown("##### Currículo")
    c1, c2 = st.columns([1, 2])
    with c1:
        mostrar_arquivo(r["curriculo"], "Currículo", key=f"dl_cv_{r['id']}")
    with c2:
        novo_cv = st.file_uploader("Anexar ou trocar currículo", type=["pdf", "doc", "docx"], key=f"up_cv_{r['id']}")
        if novo_cv is not None and st.button("Salvar currículo", key=f"salva_cv_{r['id']}"):
            atualizar(r["id"], curriculo=guardar_arquivo(f"{r['id']}_cv", novo_cv))
            avisar("Currículo salvo." + ir_para_proxima(r["id"], 0, False))
            st.rerun()

    avaliacao_candidato(r)


def avaliacao_candidato(r):
    st.markdown("##### Avaliação de perfil")
    st.caption("Cole a nota e o resumo da avaliação feita pelo Claude no projeto e anexe o arquivo completo.")
    c1, c2 = st.columns([1, 3])
    try:
        nota_atual = float(r["avaliacao_nota"].replace(",", ".")) if r["avaliacao_nota"] else None
    except ValueError:
        nota_atual = None
    nota = c1.number_input("Nota geral (0 a 10)", 0.0, 10.0, value=nota_atual, step=0.1, format="%.1f",
                           key=f"nota_{r['id']}")
    resumo = c2.text_area("Resumo executivo", r["avaliacao_resumo"], height=110, key=f"res_{r['id']}")
    arq = st.file_uploader("Avaliação completa (.md, .pdf ou .docx)", type=["md", "pdf", "docx"],
                           key=f"up_av_{r['id']}")
    if st.button("Salvar avaliação", key=f"salva_av_{r['id']}", type="primary"):
        campos = dict(avaliacao_nota="" if nota is None else f"{nota:.1f}", avaliacao_resumo=resumo.strip())
        if arq is not None:
            campos["avaliacao"] = guardar_arquivo(f"{r['id']}_avaliacao", arq)
        atualizar(r["id"], **campos)
        avisar("Avaliação salva." + ir_para_proxima(r["id"], 0, False))
        st.rerun()
    mostrar_arquivo(r["avaliacao"], "Avaliação completa", key=f"dl_av_{r['id']}")
    arq = ler_arquivo(r["avaliacao"]) if r["avaliacao"].endswith(".md") else None
    if arq:
        with st.expander("Ler avaliação completa"):
            st.markdown(arq[1].decode("utf-8", errors="ignore"))


def aba_formalizacao(r):
    if r["status_entrevista"] != "Aprovado":
        st.info("O candidato ainda não foi aprovado na entrevista. Você já pode adiantar a formalização, se quiser.")
    if r["form_enviado_em"]:
        situ = "✅ CNPJ regular" if not cnpj_pendente(r) else (
            "⚠️ Sem CNPJ" if r["possui_cnpj"] == "Não" else
            "🔎 CNPJ declarado, conferir na Etapa 2" if cnpj_declarado(r) else "⚠️ CNPJ fora das regras")
        (st.warning if cnpj_pendente(r) else st.success)(f"Formulário enviado em {data_br(r['form_enviado_em'])} · {situ}")
        resumo_declaracao_cnpj(r)
    else:
        st.warning("O candidato ainda não preencheu o formulário.")

    st.markdown("##### Enviar acesso ao candidato")
    st.caption("Copie a mensagem abaixo e mande por WhatsApp ou e-mail.")
    st.code(mensagem_acesso(r), language=None)

    with st.expander("✏️ Preencher ou corrigir a Etapa 3 pelo candidato", expanded=not r["form_enviado_em"]):
        formulario_candidato(r, prefixo="rh")


def resumo_declaracao_cnpj(r):
    """O que o candidato declarou sobre o CNPJ, para o RH ler sem precisar declarar de novo."""
    if r["possui_cnpj"] != SIM:
        return
    fonte = r["fonte_validacao"]
    origem = ("✍️ Autodeclarado pelo candidato" if "declara" in fonte.lower() else
              "✅ Conferido pelo RH" if fonte.startswith("Conferido") else "🤖 Confirmado pela consulta automática")
    regime = r["regime_tributario"] or ("MEI" if r["is_mei"] == SIM else "Não é MEI")
    with st.container(border=True):
        st.markdown(f"**CNPJ {fmt_cnpj(r['cnpj'])}**" + (f" · {r['razao_social']}" if r["razao_social"] else ""))
        c1, c2, c3 = st.columns(3)
        c1.markdown(f"Enquadramento\n\n**{regime}**")
        c2.markdown(f"CNAE {fmt_cnae(CNAE_EXIGIDO)}\n\n**{r['tem_cnae'] or '-'}**")
        c3.markdown(f"Origem\n\n**{origem}**")
        st.caption(fonte + (" · Confira no Cartão CNPJ na Etapa 2." if cnpj_declarado(r) else ""))


def anexar_cartao_pelo_rh(r):
    """Cartão CNPJ que o candidato mandou por fora do sistema (e-mail, WhatsApp): o RH anexa aqui.
    Se o candidato não tinha informado CNPJ, o RH digita o número e a validação pelo cartão é liberada."""
    pid = r["id"]
    chave_versao = f"cartao_rh_versao_{pid}"
    versao = st.session_state.setdefault(chave_versao, 0)
    sem_cnpj = r["possui_cnpj"] != SIM or not r["cnpj"]
    with st.popover("🔄 Substituir Cartão CNPJ" if r["cartao_cnpj"] else "📤 Anexar Cartão CNPJ (recebido por fora)"):
        if sem_cnpj:
            st.caption("O candidato não informou CNPJ no sistema. Digite os dados do cartão para liberar a validação.")
            cnpj = st.text_input("CNPJ *", key=f"cartao_rh_cnpj_{pid}_{versao}", placeholder="00.000.000/0000-00")
            razao = st.text_input("Razão social", key=f"cartao_rh_razao_{pid}_{versao}")
        arq = st.file_uploader("Cartão CNPJ (PDF ou imagem)", type=["pdf", "png", "jpg", "jpeg"],
                               key=f"cartao_rh_arq_{pid}_{versao}")
        if st.button("Salvar", key=f"cartao_rh_salvar_{pid}", type="primary", disabled=arq is None):
            dados = {}
            if sem_cnpj:
                if len(so_digitos(cnpj)) != 14:
                    st.error("Digite o CNPJ com 14 dígitos.")
                    return
                dados = dict(possui_cnpj=SIM, cnpj=so_digitos(cnpj), razao_social=razao.strip(),
                             cnpj_apto="", situacao_cnpj="", tem_cnae="", is_mei="",
                             fonte_validacao=f"Cartão recebido pelo RH por fora do sistema em {data_br(agora())} "
                                             "(dados declarados, conferir no cartão)")
            novo = guardar_arquivo(pid, arq)
            atualizar(pid, cartao_cnpj=novo, **dados)
            if r["cartao_cnpj"] and r["cartao_cnpj"] != novo:
                apagar_anexo(r["cartao_cnpj"])
            st.session_state[chave_versao] += 1
            avisar("Cartão CNPJ anexado pelo RH." + (" Confira e valide no bloco abaixo." if sem_cnpj else ""))
            st.rerun()


def validacao_manual_cnpj(r):
    """CNPJs recém-abertos não aparecem nas bases públicas: o RH confere no cartão e valida aqui."""
    with st.container(border=True):
        st.markdown("**🔎 Validar CNPJ pelo cartão**")
        st.caption("O candidato autodeclarou os dados abaixo (a consulta automática não confirmou ou deu diferente). "
                   "Abra o cartão CNPJ acima, ou consulte no site da Receita Federal, e confirme.")
        resumo_declaracao_cnpj(r)
        l1, l2, _ = st.columns([1, 1, 1])
        l1.link_button("Abrir consulta na Receita Federal",
                       "https://solucoes.receita.fazenda.gov.br/servicos/cnpjreva/cnpjreva_solicitacao.asp",
                       width="stretch")
        l2.link_button("Consultar optante pelo Simples Nacional",
                       "https://www8.receita.fazenda.gov.br/simplesnacional/aplicacoes.aspx?id=21", width="stretch")
        ativa = st.checkbox("Situação cadastral ATIVA", key=f"mv_ativa_{r['id']}")
        if aceita_mei(r["vaga"]):
            nao_mei = True
            st.caption(f"Para a vaga {r['vaga']} o MEI é aceito, então não é preciso conferir o enquadramento.")
        else:
            nao_mei = st.checkbox("Não é MEI (confira no Portal do Simples Nacional: "
                                  "o cartão CNPJ de MEI e de ME podem ser iguais)", key=f"mv_mei_{r['id']}")
        cnae = st.checkbox(f"Possui o CNAE {fmt_cnae(CNAE_EXIGIDO)} (principal ou secundário)", key=f"mv_cnae_{r['id']}")
        if st.button("✅ Confirmar validação do CNPJ", key=f"mv_ok_{r['id']}",
                     disabled=not (ativa and nao_mei and cnae)):
            atualizar(r["id"], is_mei=r["is_mei"] if aceita_mei(r["vaga"]) else "Não", tem_cnae=SIM, situacao_cnpj="ATIVA", cnpj_apto=SIM,
                      fonte_validacao=f"Conferido pelo RH no cartão CNPJ em {data_br(agora())}")
            avisar("CNPJ validado pelo RH." + ir_para_proxima(r["id"], 1, False))
            st.rerun()


def aba_documentos(r):
    if not r["form_enviado_em"]:
        st.warning("O candidato ainda não enviou os dados (Etapa 3). O check do TJ já pode ser registrado.")
        bloco_tj(r)
        bloco_antecedentes(r)
        return
    c1, c2 = st.columns(2)
    with c1, st.container(border=True):
        st.markdown("**Dados pessoais**")
        html(campos_html({
            "Nome completo": r["nome_completo"], "CPF": fmt_cpf(r["cpf"]), "RG": r["rg"],
            "Nascimento": data_iso_br(r["data_nascimento"]), "Tel. pessoal": r["telefone"],
            "Tel. corporativo": r["telefone_corporativo"], "E-mail pessoal": r["email"],
            "E-mail corporativo": r["email_corporativo"],
            "Estado civil": r["estado_civil"], "Endereço": r["endereco"],
        }))
        mostrar_arquivo(r["doc_identidade"], "CNH ou RG com CPF", key=f"dl_docid_{r['id']}")
        mostrar_arquivo(r["comprovante_residencia"], "Comprovante de residência", key=f"dl_compres_{r['id']}")
    with c2, st.container(border=True):
        st.markdown("**Pessoa jurídica**")
        html(campos_html({
            "Possui CNPJ": r["possui_cnpj"], "CNPJ": fmt_cnpj(r["cnpj"]), "Razão social": r["razao_social"],
            "Natureza jurídica": r["natureza_juridica"], "Situação": r["situacao_cnpj"],
            "MEI": r["is_mei"], f"CNAE {fmt_cnae(CNAE_EXIGIDO)}": r["tem_cnae"],
            "CNAE principal": r["cnae_principal"], "CNAEs secundários": r["cnaes_secundarios"],
            "Validação": r["fonte_validacao"], "Apto": r["cnpj_apto"],
            "Banco / Agência / Conta": " / ".join(x for x in (r["banco"], r["agencia"], r["conta"]) if x),
            "Chave PIX": r["chave_pix"],
        }))
        mostrar_arquivo(r["cartao_cnpj"], "Cartão CNPJ", key=f"dl_cartao_{r['id']}")
        anexar_cartao_pelo_rh(r)
    if cnpj_declarado(r):
        validacao_manual_cnpj(r)
    bloco_tj(r)
    bloco_antecedentes(r)
    st.write(f"Status da documentação: **{r['doc_status'] or 'Pendente'}**")
    faltam = [nome for campo, nome in (("tj_check", "processos no TJ"), ("ac_check", "antecedentes criminais"))
              if not r[campo]]
    sem_tj = bool(faltam)
    if faltam:
        st.info(f"Registre o check de {' e de '.join(faltam)} acima para liberar a aprovação da documentação.")
    if r["tj_check"] == "Possui processos":
        st.warning("O check do TJ encontrou processos. Avalie antes de aprovar.")
    if r["ac_check"] == "Possui registros":
        st.warning("O check de antecedentes criminais encontrou registros. Avalie antes de aprovar.")
    obs = st.text_input("Observação para o candidato (obrigatória ao reprovar)", r["doc_obs"], key=f"docobs_{r['id']}")
    b1, b2 = st.columns(2)
    if cnpj_pendente(r):
        if r["possui_cnpj"] == "Não":
            motivo = "não tem CNPJ"
        elif r["cnpj_apto"] == SIM:
            motivo = "tem CNPJ ainda não conferido pelo RH (use o bloco acima)"
        else:
            motivo = "tem CNPJ fora das regras (MEI, CNAE ou situação)"
        st.warning(f"O candidato {motivo}. Você pode **aprovar com o CNPJ pendente** e seguir com as outras etapas. "
                   "Quando o CNPJ for regularizado, volte aqui para a aprovação definitiva.")
        if r["doc_status"] != DOC_APROVADA_PEND and b1.button(
                "⏭️ Aprovar com CNPJ pendente", key=f"aprova_pend_{r['id']}", type="primary", disabled=sem_tj):
            atualizar(r["id"], doc_status=DOC_APROVADA_PEND, doc_obs=obs, doc_validado_em=agora())
            avisar("Documentação aprovada com CNPJ pendente." + ir_para_proxima(r["id"], 1, True))
            st.rerun()
    else:
        if r["doc_status"] == DOC_APROVADA_PEND:
            st.info("O CNPJ foi regularizado. Confira o cartão e aprove a documentação definitiva.")
        if r["doc_status"] != DOC_APROVADA and b1.button(
                "✅ Aprovar documentação", key=f"aprova_{r['id']}", type="primary", disabled=sem_tj):
            atualizar(r["id"], doc_status=DOC_APROVADA, doc_obs=obs, doc_validado_em=agora())
            avisar("Documentação aprovada." + ir_para_proxima(r["id"], 1, True))
            st.rerun()
    if r["doc_status"] not in DOCS_LIBERADAS and b2.button("❌ Reprovar / pedir ajuste", key=f"reprova_{r['id']}"):
        if not obs.strip():
            st.error("Descreva o ajuste necessário.")
        else:
            atualizar(r["id"], doc_status="Reprovada", doc_obs=obs, doc_validado_em=agora())
            avisar("Ajuste solicitado ao candidato." + ir_para_proxima(r["id"], 1, True), "📝")
            st.rerun()


TJ_OPCOES = {"⏳ Pendente": "", "✅ Nada consta": "Nada consta", "⚠️ Possui processos": "Possui processos"}


def bloco_tj(r):
    """Check de ações judiciais no TJ, feito pela Tatiana com os dados que ela recebe por e-mail."""
    with st.container(border=True):
        st.markdown("**⚖️ Check de processos no TJ (ações judiciais)**")
        st.caption("Quando o candidato envia os dados, a Tatiana recebe um e-mail com eles para consultar o TJ. "
                   "Registre aqui o resultado e anexe o PDF da consulta.")
        c1, c2 = st.columns(2)
        atual = next((k for k, v in TJ_OPCOES.items() if v == r["tj_check"]), "⏳ Pendente")
        versao = f"{r['id']}_{r['atualizado_em']}"
        escolha = c1.segmented_control("Resultado da consulta", list(TJ_OPCOES), default=atual, key=f"tj_{versao}")
        if r["tj_conferido_em"]:
            c1.caption(f"Registrado em {data_br(r['tj_conferido_em'])}")
        with c2:
            if r["tj_arquivo"]:
                mostrar_arquivo(r["tj_arquivo"], "PDF do TJ", key=f"dl_tj_{r['id']}")
            arq = st.file_uploader("Substituir PDF da consulta" if r["tj_arquivo"] else "PDF da consulta de processos",
                                   type=["pdf", "png", "jpg", "jpeg"], key=f"tj_arq_{versao}")
        b1, b2 = st.columns(2)
        if r["form_enviado_em"] and usa_email():
            if r["tj_email_em"]:
                b2.caption(f"Dados enviados à Tatiana em {data_br(r['tj_email_em'])}.")
            if b2.button("📧 Reenviar dados para a Tatiana" if r["tj_email_em"] else "📧 Enviar dados para a Tatiana",
                         key=f"tj_email_{r['id']}"):
                try:
                    enviar_resumo(r, ["Envio pelo RH: dados para o check de processos no TJ"], check_tj=True)
                    _marcar_email_tj(r["id"])
                    avisar("E-mail do check do TJ enviado para a Tatiana, com o comercial em cópia.", "📧")
                except Exception as e:
                    avisar(f"Não consegui enviar o e-mail: {e}", "⚠️")
                st.rerun()
        if b1.button("Salvar check do TJ", key=f"tj_salvar_{r['id']}"):
            valor = TJ_OPCOES.get(escolha, "")
            campos = {"tj_check": valor}
            if valor != r["tj_check"]:
                campos["tj_conferido_em"] = agora() if valor else ""
            if arq is not None:
                campos["tj_arquivo"] = guardar_arquivo(f"{r['id']}_tj", arq)
            atualizar(r["id"], **campos)
            avisar("Check do TJ salvo." + ("" if campos.get("tj_arquivo") or r["tj_arquivo"] or not valor
                                            else " Falta anexar o PDF da consulta."))
            st.rerun()


AC_OPCOES = {"⏳ Pendente": "", "✅ Nada consta": "Nada consta", "⚠️ Possui registros": "Possui registros"}


def bloco_antecedentes(r):
    """Check de antecedentes criminais, com a certidão anexada."""
    with st.container(border=True):
        st.markdown("**🛡️ Check de antecedentes criminais**")
        st.caption("Registre o resultado da certidão de antecedentes criminais e anexe o arquivo.")
        c1, c2 = st.columns(2)
        atual = next((k for k, v in AC_OPCOES.items() if v == r["ac_check"]), "⏳ Pendente")
        versao = f"{r['id']}_{r['atualizado_em']}"
        escolha = c1.segmented_control("Resultado da certidão", list(AC_OPCOES), default=atual, key=f"ac_{versao}")
        if r["ac_conferido_em"]:
            c1.caption(f"Registrado em {data_br(r['ac_conferido_em'])}")
        with c2:
            if r["ac_arquivo"]:
                mostrar_arquivo(r["ac_arquivo"], "certidão", key=f"dl_ac_{r['id']}")
            arq = st.file_uploader("Substituir certidão" if r["ac_arquivo"] else "Certidão de antecedentes criminais",
                                   type=["pdf", "png", "jpg", "jpeg"], key=f"ac_arq_{versao}")
        if st.button("Salvar check de antecedentes", key=f"ac_salvar_{r['id']}"):
            valor = AC_OPCOES.get(escolha, "")
            campos = {"ac_check": valor}
            if valor != r["ac_check"]:
                campos["ac_conferido_em"] = agora() if valor else ""
            if arq is not None:
                campos["ac_arquivo"] = guardar_arquivo(f"{r['id']}_ac", arq)
            atualizar(r["id"], **campos)
            avisar("Check de antecedentes salvo." + ("" if campos.get("ac_arquivo") or r["ac_arquivo"] or not valor
                                                      else " Falta anexar a certidão."))
            st.rerun()


def aba_contrato(r):
    enviado = ck(r, "contrato_enviado", "Contrato de parceria enviado para assinatura", "ce")
    assinado = ck(r, "contrato_assinado", "Contrato assinado por ambas as partes", "ca")
    c1, c2 = st.columns([2, 1])
    arq = c1.file_uploader("Contrato assinado (PDF ou imagem)", type=["pdf", "png", "jpg", "jpeg"],
                           key=f"up_ct_{r['id']}_{r['atualizado_em']}")
    with c2:
        mostrar_arquivo(r["contrato_arquivo"], "Contrato assinado", key=f"dl_ct_{r['id']}")
    if arq is not None:  # anexar o contrato assinado já marca envio e assinatura
        enviado = assinado = True
    if st.button("Salvar contrato", key=f"salva_ct_{r['id']}", type="primary"):
        if assinado and not enviado:
            st.error("Marque o envio antes da assinatura.")
        elif assinado and arq is None and not r["contrato_arquivo"]:
            st.error("Anexe o contrato assinado para registrar a assinatura.")
        else:
            campos = dict(contrato_enviado=sn(enviado), contrato_assinado=sn(assinado),
                          contrato_data=agora() if assinado and not r["contrato_data"] else r["contrato_data"])
            if arq is not None:
                campos["contrato_arquivo"] = guardar_arquivo(f"{r['id']}_contrato", arq)
            atualizar(r["id"], **campos)
            avisar("Contrato salvo." + ir_para_proxima(r["id"], 3, True))
            st.rerun()
    if r["contrato_data"]:
        st.caption(f"Assinatura registrada em {data_br(r['contrato_data'])}.")


def aba_acessos(r):
    acessos = [
        ("ti_email", "Criação de e-mail corporativo", "E-mail corporativo", "nome@empresa.com.br"),
        ("ti_looker", "Acesso ao sistema de gestão Looker", "Usuário Looker", ""),
        ("ti_propostas", "Acesso ao sistema de digitação de propostas", "Usuário do sistema de propostas", ""),
    ]
    campos, faltando = {}, []
    st.caption("Marque **OK** quando estiver feito, **N/A** quando o prestador não for elegível "
               "ou **Pendente** enquanto ainda falta fazer.")
    st.markdown("###### Acessos")
    for campo, rotulo, rotulo_usuario, exemplo in acessos:
        c1, c2, c3 = st.columns([2, 1.7, 2.3], vertical_alignment="center")
        with c1:
            linha_item(rotulo)
        with c2:
            situacao = ok_na(r, campo, campo)
        usuario = c3.text_input(rotulo_usuario, r[f"{campo}_usuario"], placeholder=f"{rotulo_usuario} ({exemplo})"
                                if exemplo else rotulo_usuario, label_visibility="collapsed",
                                key=f"{campo}_usuario_{r['id']}").strip()
        if usuario and not situacao:
            situacao = SIM  # informar o usuário já marca o acesso como liberado
        if situacao == NA:
            usuario = ""
        msg = (erro_email(usuario) if campo == "ti_email" else erro_usuario(usuario)) if situacao == SIM else ""
        if msg:
            faltando.append(f"{rotulo_usuario}: {msg}")
        campos[campo], campos[f"{campo}_usuario"] = situacao, usuario
    st.markdown("###### Materiais entregues")
    for campo, rotulo in [("mat_computador", "Computador corporativo"), ("mat_celular", "Celular corporativo"),
                          ("mat_uniforme", "Uniforme")]:
        c1, c2, c3 = st.columns([2, 1.7, 2.3], vertical_alignment="center")
        with c1:
            linha_item(rotulo)
        with c2:
            campos[campo] = ok_na(r, campo, campo)
        if campo == "mat_celular":
            numero = c3.text_input("Telefone corporativo", fmt_tel(r["telefone_corporativo"]),
                                   placeholder="Número do celular corporativo (opcional)", label_visibility="collapsed",
                                   key=f"tel_corp_{r['id']}").strip()
            msg = erro_tel_corporativo(numero)
            if msg:
                faltando.append(f"Telefone corporativo: {msg}")
            campos["telefone_corporativo"] = fmt_tel(numero) if numero else ""
    if st.button("Salvar acessos", key=f"salva_ti_{r['id']}", type="primary"):
        if faltando:
            for f in faltando:
                st.error(f)
            return
        atualizar(r["id"], **campos)
        avisar("Acessos salvos." + ir_para_proxima(r["id"], 4, True))
        st.rerun()


def aba_integracao(r):
    links = secret("links", {}) or {}
    materiais = [
        ("onb_material", "Material de Onboarding (manuais e processos)", "material_onboarding"),
        ("onb_metas", "Detalhamento de metas e comissionamento", "metas_comissionamento"),
        ("onb_cultura", "Cultura organizacional e código de conduta", "cultura_conduta"),
    ]
    marcados = {}
    st.caption("Marque **OK** quando o conteúdo for apresentado, **N/A** quando não se aplicar ao prestador "
               "ou **Pendente** enquanto ainda falta fazer.")
    for campo, rotulo, chave_link in materiais:
        c1, c2, c3 = st.columns([2.6, 1.3, 1], vertical_alignment="center")
        with c1:
            linha_item(rotulo)
        with c2:
            marcados[campo] = ok_na(r, campo, campo)
        url = links.get(chave_link) if hasattr(links, "get") else None
        if url:
            c3.link_button("Abrir", url)
    try:
        di = date.fromisoformat(r["data_integracao"]) if r["data_integracao"] else date.today()
    except ValueError:
        di = date.today()
    c1, c2 = st.columns(2)
    data_int = c1.date_input("Data da reunião de integração", di, format="DD/MM/YYYY", key=f"di_{r['id']}")
    padrinho = c2.text_input("Padrinho responsável pelo primeiro mês *", r["padrinho"], key=f"pad_{r['id']}")
    if st.button("Salvar integração", key=f"salva_onb_{r['id']}", type="primary"):
        if padrinho.strip() and erro_nome(padrinho, completo=False):
            st.error("Padrinho: " + erro_nome(padrinho, completo=False))
            return
        atualizar(r["id"], data_integracao=data_int.isoformat(), padrinho=padrinho.strip(),
                  **marcados)
        avisar("Integração salva." + ir_para_proxima(r["id"], 5, True))
        st.rerun()


def campo_data_inicio(r, rotulo):
    try:
        atual = date.fromisoformat(r["operacao_iniciada_em"][:10])
    except ValueError:
        atual = hora_brasilia().date()
    return st.date_input(rotulo, atual, format="DD/MM/YYYY", max_value=hora_brasilia().date(),
                         key=f"inicio_{r['id']}_{r['atualizado_em']}")


def aba_inicio(r):
    if r["status_final"] == STATUS_ATIVO:
        st.success(f"🎉 {STATUS_ATIVO} desde {data_inicio_br(r['operacao_iniciada_em'])}.")
        c1, c2, _ = st.columns([1, 1, 2], vertical_alignment="bottom")
        with c1:
            nova = campo_data_inicio(r, "Data de início da operação")
        if c2.button("💾 Salvar data", key=f"salva_inicio_{r['id']}",
                     disabled=nova.isoformat() == r["operacao_iniciada_em"][:10]):
            atualizar(r["id"], operacao_iniciada_em=nova.isoformat())
            avisar(f"Data de início alterada para {nova.strftime('%d/%m/%Y')}.")
            st.rerun()
        return
    pend = pendencias(r)
    if not cnpj_pendente(r) and r["doc_status"] == DOC_APROVADA_PEND:
        pend.append("Aprovação definitiva dos documentos")
    if pend:
        st.warning("Ainda há pendências: **" + ", ".join(pend) + "**.")
        forcar = st.checkbox("Iniciar a operação mesmo com essas pendências", key=f"forca_{r['id']}")
    else:
        st.write("Todas as etapas foram concluídas. Confirme o início das operações.")
        forcar = True
    c1, _ = st.columns([1, 3])
    with c1:
        inicio = campo_data_inicio(r, "Data de início da operação (pode ser retroativa)")
    if st.button("🚀 Iniciar operação", key=f"ativa_{r['id']}", type="primary", disabled=not forcar):
        atualizar(r["id"], status_final=STATUS_ATIVO, operacao_iniciada_em=inicio.isoformat())
        avisar("Operação iniciada! Prestador ativo." + ir_para_proxima(r["id"], 6, True), "🚀")
        st.rerun()


# ---------------------------------------------------------------------------
# Comparativo por vaga
# ---------------------------------------------------------------------------
def slug(txt):
    return re.sub(r"[^a-z0-9]+", "-", txt.lower()).strip("-") or "vaga"


def comparativo():
    df = carregar()
    if df.empty:
        st.info("Nenhum candidato cadastrado ainda.")
        return
    vagas = sorted(v for v in df["vaga"].unique() if v)
    vaga = st.selectbox("Vaga", vagas, key="comp_vaga")
    d = df[df["vaga"] == vaga].copy()
    d["nota"] = pd.to_numeric(d["avaliacao_nota"].str.replace(",", "."), errors="coerce")
    d = d.sort_values("nota", ascending=False, na_position="last")
    d.insert(0, "posicao", range(1, len(d) + 1))
    d["Currículo"] = d["curriculo"].map(lambda v: "Sim" if v else "")

    st.markdown(f"##### Ranking · {vaga}")
    st.caption(f"{d['nota'].notna().sum()} de {len(d)} candidatos com avaliação.")
    st.dataframe(
        d[["posicao", "nome", "nota", "status_entrevista", "avaliacao_resumo", "Currículo"]].rename(columns={
            "posicao": "#", "nome": "Nome", "nota": "Nota", "status_entrevista": "Status",
            "avaliacao_resumo": "Resumo executivo"}),
        hide_index=True, width="stretch",
        column_config={"Nota": st.column_config.ProgressColumn("Nota", min_value=0, max_value=10, format="%.1f")},
    )

    st.markdown("##### Comparativo detalhado")
    base = f"comparativo_{slug(vaga)}"
    if nuvem():
        try:
            existentes = listar_nuvem(base + ".")
        except Exception:
            existentes = []
        prefixo = nuvem() + ":"
    else:
        existentes = [p.name for p in sorted(UPLOAD_DIR.glob(base + ".*"))] if UPLOAD_DIR.exists() else []
        prefixo = "local:"
    arq = ler_arquivo(prefixo + existentes[-1]) if existentes else None
    if arq:
        nome_arq, conteudo = arq
        st.download_button(f"📎 Baixar {nome_arq}", conteudo, nome_arq, key="dl_comp")
        try:
            from io import BytesIO

            if nome_arq.endswith(".xlsx"):
                st.dataframe(pd.read_excel(BytesIO(conteudo)), hide_index=True, width="stretch")
            elif nome_arq.endswith(".csv"):
                st.dataframe(pd.read_csv(BytesIO(conteudo)), hide_index=True, width="stretch")
            elif nome_arq.endswith(".md"):
                with st.expander("Ler comparativo", expanded=True):
                    st.markdown(conteudo.decode("utf-8", errors="ignore"))
        except Exception as e:
            st.warning(f"Não consegui exibir o arquivo ({e}). Use o botão de download.")
    else:
        st.caption("Nenhum comparativo detalhado anexado para esta vaga.")
    novo = st.file_uploader("Anexar ou trocar comparativo (.xlsx, .csv ou .md)", type=["xlsx", "csv", "md"],
                            key=f"up_comp_{slug(vaga)}")
    if novo is not None and st.button("Salvar comparativo", key="salva_comp"):
        nome_novo = base + Path(novo.name).suffix.lower()
        if nuvem():
            for antigo in existentes:
                apagar_nuvem(antigo)
            gravar_nuvem(nome_novo, novo.getvalue(), novo.type)
        else:
            UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            for antigo in existentes:
                (UPLOAD_DIR / antigo).unlink(missing_ok=True)
            (UPLOAD_DIR / nome_novo).write_bytes(novo.getvalue())
        avisar("Comparativo salvo.")
        st.rerun()


# =============================================================================
# PAGAMENTOS (resumo de comissionamento enviado ao parceiro)
# =============================================================================
COPIA_PAGAMENTO_PADRAO = ["financeirolancefinanciamentos@gmail.com"]
VALOR_POR_SEGURO = 20.0
LARANJA, AZUL_ESCURO, VERDE = "#F58220", "#1E2A4A", "#2EAA5C"
# (chave, rótulo) dos detalhes de cada modelo. "auto" = calculado; "desconto" = abatido do total.
MODELOS_PAGAMENTO = {
    "Modelo Novo": [
        ("comissao_producao", "Comissão por Produção", ""),
        ("ajuda_custo", "Ajuda de Custo", ""),
        ("bonus_performance", "Bônus de Performance", ""),
        ("complementos", "Complementos", ""),
        ("premiacao", "Premiação", ""),
        ("adiantamento", "Adiantamento", "desconto"),
    ],
    "Modelo Antigo": [
        ("comissao_producao", "Comissão por Produção", "auto"),
        ("comissao_seguros", f"Comissão Seguros (R$ {VALOR_POR_SEGURO:.0f} por Seguro)", "auto"),
        ("plus_meta", "Plus Atingimento de Meta", ""),
        ("ajuda_custo", "Ajuda de Custo", ""),
        ("premiacao", "Premiação", ""),
        ("adiantamento", "Adiantamento", "desconto"),
    ],
}


def fmt_brl(v):
    s = f"{abs(v):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return ("- " if v < 0 else "") + f"R$ {s}"


def ler_valor(txt):
    """Aceita 1.087.875,00 / 1087875,00 / 1087875.00 / R$ 500. Retorna None se não for número."""
    t = re.sub(r"[R$\s]", "", str(txt or ""))
    if not t:
        return 0.0
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    elif t.count(".") > 1 or re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")
    try:
        return round(float(t), 2)
    except ValueError:
        return None


def fmt_valor_campo(txt):
    v = ler_valor(txt)
    return txt if v is None or not str(txt).strip() else fmt_brl(v).replace("R$ ", "")


def calcular_pagamento(d):
    """Completa os campos calculados e o total. d tem os dados gerais e os detalhes do modelo."""
    if d["modelo"] == "Modelo Antigo":
        d["comissao_producao"] = round(d["producao"] * d["pct_comissao"] / 100, 2)
        d["comissao_seguros"] = round(d["n_seguros"] * VALOR_POR_SEGURO, 2)
    total = 0.0
    for chave, _, tipo in MODELOS_PAGAMENTO[d["modelo"]]:
        total += -d[chave] if tipo == "desconto" else d[chave]
    d["total"] = round(total, 2)
    return d


def linhas_pagamento(d):
    """(rótulo, valor) na ordem do resumo: dados gerais e detalhes da comissão."""
    gerais = [
        ("Período de Referência", f"{d['inicio'].strftime('%d/%m/%Y')} à {d['fim'].strftime('%d/%m/%Y')}"),
        ("Parceiro", d["parceiro"]),
        ("CNPJ do Parceiro", fmt_cnpj(d["cnpj"])),
        ("E-mail do Parceiro", d["email"]),
        ("Número de Contratos", str(d["n_contratos"])),
        ("Número de Seguros", str(d["n_seguros"])),
        ("Quantidade de Taxas", str(d.get("n_taxas", 0))),
        ("Produção Comissionada", fmt_brl(d["producao"])),
        ("Comissão Total (Valor a Receber)", fmt_brl(d["total"])),
    ]
    detalhes = []
    if d["modelo"] == "Modelo Antigo":
        detalhes.append(("% Comissão", f"{d['pct_comissao']:.2f}".rstrip("0").rstrip(".").replace(".", ",") + "%"))
    for chave, rotulo, tipo in MODELOS_PAGAMENTO[d["modelo"]]:
        detalhes.append((rotulo, fmt_brl(-d[chave] if tipo == "desconto" and d[chave] else d[chave])))
    detalhes.append(("Data e Hora do Registro", d["registro"]))
    return gerais, detalhes


def resumo_pagamento_html(d):
    """Cartão do resumo (corpo do e-mail e prévia na tela). Só tabelas e estilos inline, para o Gmail."""
    gerais, detalhes = linhas_pagamento(d)
    check = (f'<span style="display:inline-block;width:16px;height:16px;border-radius:8px;background:{VERDE};'
             'color:#fff;font-size:11px;line-height:16px;text-align:center;font-weight:bold;">&#10003;</span>')

    def linhas(itens):
        return "".join(f'<tr><td style="width:24px;padding:5px 0;vertical-align:top;">{check}</td>'
                       f'<td style="padding:5px 0;font-size:14px;color:#1F2937;">'
                       f'<b style="color:{AZUL_ESCURO};">{esc(k)}:</b> {esc(v)}</td></tr>' for k, v in itens)

    return (
        '<div style="background:#F3F4F6;padding:18px 8px;font-family:Arial,Helvetica,sans-serif;">'
        '<div style="max-width:520px;margin:0 auto;background:#fff;border-radius:16px;padding:24px 22px;'
        'box-shadow:0 1px 4px rgba(0,0,0,.08);">'
        f'<div style="text-align:center;line-height:1;"><div style="font-size:30px;font-weight:800;color:{LARANJA};'
        f'letter-spacing:1px;">EHS</div><div style="font-size:10px;font-weight:700;color:{AZUL_ESCURO};'
        'letter-spacing:2px;margin-top:2px;">NEGÓCIOS</div></div>'
        f'<h2 style="text-align:center;color:{LARANJA};font-size:24px;margin:18px 0 16px;">Resumo de Comissionamento</h2>'
        '<div style="border:1px solid #E5E7EB;border-radius:12px;padding:14px 18px;">'
        f'<table style="border-collapse:collapse;width:100%;">{linhas(gerais)}</table>'
        f'<div style="font-weight:bold;color:{LARANJA};font-size:15px;margin:14px 0 4px;">Detalhes da Comissão</div>'
        f'<table style="border-collapse:collapse;width:100%;">{linhas(detalhes)}</table>'
        '<hr style="border:none;border-top:1px solid #D1D5DB;margin:16px 0;">'
        f'<div style="text-align:center;font-size:21px;color:#1F2937;"><b>Total a Receber:</b> {fmt_brl(d["total"])}</div>'
        '</div></div></div>'
    )


def _pdf_txt(s):
    return str(s).replace("−", "-").encode("latin-1", "replace").decode("latin-1")


def resumo_pagamento_pdf(d):
    """Mesmo resumo do e-mail em PDF (fpdf2, fontes padrão)."""
    from fpdf import FPDF

    def cor(h):
        return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))

    gerais, detalhes = linhas_pagamento(d)
    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(False)
    pdf.add_page()
    pdf.set_fill_color(243, 244, 246)
    pdf.rect(0, 0, 210, 297, style="F")
    x0, w = 25, 160
    altura = 74 + 8.5 * (len(gerais) + len(detalhes)) + 22
    pdf.set_fill_color(255, 255, 255)
    pdf.set_draw_color(229, 231, 235)
    pdf.rect(x0, 15, w, altura, style="DF", round_corners=True, corner_radius=6)
    pdf.set_text_color(*cor(LARANJA))
    pdf.set_font("Helvetica", "B", 26)
    pdf.set_xy(x0, 22)
    pdf.cell(w, 10, "EHS", align="C")
    pdf.set_text_color(*cor(AZUL_ESCURO))
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_xy(x0, 32)
    pdf.cell(w, 4, _pdf_txt("N E G Ó C I O S"), align="C")
    pdf.set_text_color(*cor(LARANJA))
    pdf.set_font("Helvetica", "B", 20)
    pdf.set_xy(x0, 42)
    pdf.cell(w, 10, "Resumo de Comissionamento", align="C")
    xi, wi = x0 + 8, w - 16
    y = 58
    pdf.set_draw_color(229, 231, 235)
    pdf.rect(xi, y, wi, altura - (y - 15) - 8, style="D", round_corners=True, corner_radius=4)
    y += 6

    def linha(rotulo, valor, y):
        pdf.set_fill_color(*cor(VERDE))
        pdf.ellipse(xi + 6, y + 0.8, 4.2, 4.2, style="F")
        pdf.set_draw_color(255, 255, 255)
        pdf.set_line_width(0.6)
        pdf.line(xi + 7.0, y + 3.0, xi + 7.9, y + 3.9)
        pdf.line(xi + 7.9, y + 3.9, xi + 9.3, y + 2.0)
        pdf.set_line_width(0.2)
        pdf.set_xy(xi + 13, y)
        pdf.set_text_color(*cor(AZUL_ESCURO))
        pdf.set_font("Helvetica", "B", 10.5)
        r = _pdf_txt(rotulo + ": ")
        pdf.cell(pdf.get_string_width(r), 6, r)
        pdf.set_text_color(31, 41, 55)
        pdf.set_font("Helvetica", "", 10.5)
        pdf.cell(wi - 20 - pdf.get_string_width(r), 6, _pdf_txt(valor))

    for k, v in gerais:
        linha(k, v, y)
        y += 8.5
    pdf.set_xy(xi + 6, y + 1)
    pdf.set_text_color(*cor(LARANJA))
    pdf.set_font("Helvetica", "B", 11.5)
    pdf.cell(wi, 6, _pdf_txt("Detalhes da Comissão"))
    y += 9
    for k, v in detalhes:
        linha(k, v, y)
        y += 8.5
    y += 3
    pdf.set_draw_color(209, 213, 219)
    pdf.line(xi + 6, y, xi + wi - 6, y)
    y += 6
    pdf.set_text_color(31, 41, 55)
    rot, val = "Total a Receber: ", fmt_brl(d["total"])
    pdf.set_font("Helvetica", "B", 16)
    lr = pdf.get_string_width(rot)
    pdf.set_font("Helvetica", "", 16)
    lv = pdf.get_string_width(_pdf_txt(val))
    pdf.set_xy(x0 + (w - lr - lv) / 2, y)
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(lr, 8, rot)
    pdf.set_font("Helvetica", "", 16)
    pdf.cell(lv, 8, _pdf_txt(val))
    return bytes(pdf.output())


def nome_pdf_pagamento(d):
    return f"Resumo de Comissionamento - {re.sub(r'[^A-Za-z0-9 ._-]', '', sem_acento(d['parceiro']))} - " \
           f"{d['inicio'].strftime('%m-%Y')}.pdf"


def sem_acento(t):
    import unicodedata
    return unicodedata.normalize("NFKD", str(t)).encode("ascii", "ignore").decode()


def enviar_pagamento(d, pdf):
    import smtplib
    from email.message import EmailMessage

    copia = list(cfg_email("copia_pagamentos", COPIA_PAGAMENTO_PADRAO))
    gerais, detalhes = linhas_pagamento(d)
    msg = EmailMessage()
    msg["Subject"] = f"Resumo de Comissionamento · {d['parceiro']} · {gerais[0][1]}"
    msg["From"] = f"EHS Negócios <{cfg_email('remetente')}>"
    msg["To"] = d["email"]
    if copia:
        msg["Cc"] = ", ".join(copia)
    msg.set_content("Resumo de Comissionamento\n\n" + "\n".join(f"{k}: {v}" for k, v in gerais)
                    + "\n\nDetalhes da Comissão\n" + "\n".join(f"{k}: {v}" for k, v in detalhes)
                    + f"\n\nTotal a Receber: {fmt_brl(d['total'])}\n\nO resumo também segue em PDF anexo.")
    msg.add_alternative(resumo_pagamento_html(d), subtype="html")
    msg.add_attachment(pdf, maintype="application", subtype="pdf", filename=nome_pdf_pagamento(d))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
        smtp.login(cfg_email("remetente"), str(cfg_email("senha_app")).replace(" ", ""))
        smtp.send_message(msg)


def pagamento_individual():
    v = st.session_state.setdefault("pag_versao", 0)  # muda a cada envio para limpar o formulário

    def k(nome):
        return f"pag_{nome}_{v}"

    erros = st.session_state.get("pag_erros", {})
    modelo = st.segmented_control("Template", list(MODELOS_PAGAMENTO), default="Modelo Novo", key="pag_modelo",
                                  required=True)

    # Preenche parceiro, CNPJ e e-mail a partir de um prestador já cadastrado (opcional).
    df = carregar()
    cadastrados = {f"{r['nome_completo'] or r['nome']} · {r['vaga']}": r for _, r in df.iterrows()}

    def ao_escolher():
        r = cadastrados.get(st.session_state.get(k("cad")))
        if r is not None:
            st.session_state[k("parceiro")] = r["nome_completo"] or r["nome"]
            st.session_state[k("cnpj")] = fmt_cnpj(r["cnpj"])
            st.session_state[k("email")] = r["email_corporativo"] or r["email"]

    with st.container(border=True):
        st.markdown("**Dados do parceiro**")
        st.selectbox("Puxar dados de um prestador cadastrado (opcional)", list(cadastrados), index=None,
                     placeholder="Digite para buscar", key=k("cad"), on_change=ao_escolher)
        c1, c2 = st.columns(2)
        inicio = c1.date_input("Período de Referência: início *", key=k("inicio"), format="DD/MM/YYYY",
                               value=(date.today().replace(day=1) - pd.Timedelta(days=1)).replace(day=1))
        fim = c2.date_input("Período de Referência: fim *", key=k("fim"), format="DD/MM/YYYY",
                            value=date.today().replace(day=1) - pd.Timedelta(days=1))
        mostrar_erro(c2, erros.get("periodo"))
        parceiro = st.text_input("Parceiro *", key=k("parceiro"))
        mostrar_erro(st, erros.get("parceiro"))
        c1, c2 = st.columns(2)
        cnpj = c1.text_input("CNPJ do Parceiro *", key=k("cnpj"), placeholder="00.000.000/0000-00",
                             on_change=formatar(k("cnpj"), fmt_cnpj))
        mostrar_erro(c1, erros.get("cnpj"))
        email = c2.text_input("E-mail do Parceiro *", key=k("email"), placeholder="nome@email.com",
                              help="Ao puxar um prestador cadastrado, vem o e-mail corporativo (ou o pessoal, se não houver).",
                              on_change=formatar(k("email"), lambda x: x.strip()))
        mostrar_erro(c2, erros.get("email"))
        c1, c2, c4, c3 = st.columns(4)
        n_contratos = c1.number_input("Número de Contratos", min_value=0, step=1, key=k("contratos"))
        n_seguros = c2.number_input("Número de Seguros", min_value=0, step=1, key=k("seguros"))
        n_taxas = c4.number_input("Quantidade de Taxas", min_value=0, step=1, key=k("taxas"))
        producao_txt = c3.text_input("Produção Comissionada (R$)", key=k("producao"), placeholder="0,00",
                                     on_change=formatar(k("producao"), fmt_valor_campo))
        mostrar_erro(c3, erros.get("producao"))

    valores = {"producao": ler_valor(producao_txt)}
    with st.container(border=True):
        st.markdown(f"**Detalhes da Comissão** · {modelo}")
        pct = 0.0
        if modelo == "Modelo Antigo":
            pct = st.number_input("% Comissão", min_value=0.0, max_value=100.0, step=0.05, format="%.2f",
                                  key=k("pct"))
        cols = st.columns(2)
        i = 0
        for chave, rotulo, tipo in MODELOS_PAGAMENTO[modelo]:
            col = cols[i % 2]
            i += 1
            if tipo == "auto":
                continue
            txt = col.text_input(f"{rotulo} (R$)", key=k(chave), placeholder="0,00",
                                 help="Valor descontado do total." if tipo == "desconto" else None,
                                 on_change=formatar(k(chave), fmt_valor_campo))
            mostrar_erro(col, erros.get(chave))
            valores[chave] = ler_valor(txt)
        if modelo == "Modelo Antigo":
            st.caption(f"Comissão por Produção = Produção Comissionada × % Comissão. "
                       f"Comissão Seguros = Número de Seguros × R$ {VALOR_POR_SEGURO:.0f}. "
                       "Os dois são calculados sozinhos.")
        st.caption("Comissão Total (Valor a Receber) = soma dos valores acima, menos o Adiantamento.")

    invalidos = {c: "Valor inválido. Use o formato 1.234,56." for c, x in valores.items() if x is None}
    d = {c: (x or 0.0) for c, x in valores.items()}
    d.update(modelo=modelo, inicio=inicio, fim=fim, parceiro=parceiro.strip(), cnpj=so_digitos(cnpj),
             email=email.strip(), n_contratos=int(n_contratos), n_seguros=int(n_seguros), n_taxas=int(n_taxas), pct_comissao=pct,
             registro=hora_brasilia().strftime("%d/%m/%Y, %H:%M:%S"))
    for chave, _, _ in MODELOS_PAGAMENTO[modelo]:
        d.setdefault(chave, 0.0)
    calcular_pagamento(d)

    st.markdown("##### Prévia do e-mail e do PDF")
    st.html(resumo_pagamento_html(d))
    copia = ", ".join(cfg_email("copia_pagamentos", COPIA_PAGAMENTO_PADRAO))
    st.caption(f"Vai para **{d['email'] or 'o e-mail do parceiro'}**, com cópia para {copia}, com o PDF anexo. "
               "A data e hora do registro são as do envio.")
    c1, c2 = st.columns(2)
    c1.download_button("📄 Baixar PDF", data=lambda: resumo_pagamento_pdf(d), file_name=nome_pdf_pagamento(d),
                       mime="application/pdf", on_click="ignore", width="stretch")
    if c2.button("📧 Enviar", type="primary", width="stretch", key="pag_enviar"):
        novos = dict(invalidos)
        if not d["parceiro"]:
            novos["parceiro"] = "Campo obrigatório."
        if len(d["cnpj"]) != 14:
            novos["cnpj"] = "Digite o CNPJ com 14 dígitos."
        if erro_email(d["email"]):
            novos["email"] = erro_email(d["email"])
        if fim < inicio:
            novos["periodo"] = "O fim do período é antes do início."
        st.session_state["pag_erros"] = novos
        if novos:
            st.rerun()
        if not usa_email():
            st.error("O envio de e-mail não está configurado (Secrets [email]). Baixe o PDF e envie à mão.")
            return
        try:
            enviar_pagamento(d, resumo_pagamento_pdf(d))
        except Exception as e:
            st.error(f"Não foi possível enviar o e-mail: {e}")
            return
        st.session_state["pag_versao"] += 1
        st.session_state.pop("pag_erros", None)
        avisar(f"Resumo de comissionamento enviado para {d['email']} (cópia: {copia}).", "📧")
        st.rerun()


COLUNAS_PAG_LOTE = {
    "Início do período": "inicio", "Fim do período": "fim",
    "Parceiro": "parceiro", "CNPJ do Parceiro": "cnpj", "E-mail do Parceiro": "email",
    "Número de Contratos": "n_contratos", "Número de Seguros": "n_seguros", "Quantidade de Taxas": "n_taxas",
    "Produção Comissionada": "producao",
    "% Comissão": "pct_comissao", "Comissão por Produção": "comissao_producao",
    "Plus Atingimento de Meta": "plus_meta", "Ajuda de Custo": "ajuda_custo",
    "Bônus de Performance": "bonus_performance", "Complementos": "complementos", "Premiação": "premiacao",
    "Adiantamento": "adiantamento",
}
APELIDOS_PAG = {"Número de Taxas": "Quantidade de Taxas", "Taxas": "Quantidade de Taxas"}
COLUNAS_PAG_BASE = ["Início do período", "Fim do período", "Parceiro", "CNPJ do Parceiro", "E-mail do Parceiro",
                    "Número de Contratos", "Número de Seguros", "Quantidade de Taxas", "Produção Comissionada"]
COLUNAS_PAG_MODELO = {
    "Modelo Novo": COLUNAS_PAG_BASE + ["Comissão por Produção", "Ajuda de Custo", "Bônus de Performance",
                                       "Complementos", "Premiação", "Adiantamento"],
    "Modelo Antigo": COLUNAS_PAG_BASE + ["% Comissão", "Plus Atingimento de Meta", "Ajuda de Custo", "Premiação",
                                         "Adiantamento"],
}
ABAS_PAG = {"Modelo Novo": "Pag_modelo_novo", "Modelo Antigo": "Pag_modelo_antigo"}
VALORES_PAG = ("producao", "comissao_producao", "plus_meta", "ajuda_custo", "bonus_performance", "complementos",
               "premiacao", "adiantamento")
FORMATO_RS = '"R$"\\ #,##0.00;[Red]\\-"R$"\\ #,##0.00'


def rotulo_pag(col):
    """Cabeçalho mostrado na planilha: valores em reais levam (R$)."""
    return f"{col} (R$)" if COLUNAS_PAG_LOTE.get(col) in VALORES_PAG else col


def padronizar_colunas_pag(tab):
    """Aceita cabeçalhos sem acento, em maiúsculas ou com (R$), ex.: Bonus de Performance."""
    def chave(c):
        return " ".join(_cabecalho(c).replace("(r$)", "").replace("r$", "").split())
    oficiais = {chave(c): c for c in COLUNAS_PAG_LOTE}
    oficiais.update({chave(a): c for a, c in APELIDOS_PAG.items()})
    return tab.rename(columns={c: oficiais.get(chave(c), c) for c in tab.columns})


def planilha_pagamentos_modelo(df):
    """Um Excel só: uma aba por modelo, já com os prestadores ativos (nome, CNPJ e e-mail corporativo)."""
    from openpyxl.styles import Font, PatternFill

    hoje = hora_brasilia().date()
    fim = hoje.replace(day=1) - pd.Timedelta(days=1)
    ini = fim.replace(day=1)
    ativos = df[df["status_final"] == STATUS_ATIVO].sort_values("nome") if not df.empty else df
    linhas = [{"Início do período": ini.strftime("%d/%m/%Y"), "Fim do período": fim.strftime("%d/%m/%Y"),
               "Parceiro": r["nome_completo"] or r["nome"],
               "CNPJ do Parceiro": fmt_cnpj(r["cnpj"]) if r["cnpj"] else "",
               "E-mail do Parceiro": r["email_corporativo"] or r["email"]} for _, r in ativos.iterrows()]
    instr = pd.DataFrame({"Como preencher": [
        f"Aba {ABAS_PAG['Modelo Novo']}: parceiros do Modelo Novo. Aba {ABAS_PAG['Modelo Antigo']}: parceiros "
        "do Modelo Antigo. As duas abas já vêm com todos os ativos: preencha cada parceiro só na aba do seu modelo.",
        "Uma linha por parceiro. Linhas sem valores (produção e comissões zeradas) são ignoradas; pode apagá-las.",
        "Parceiro é o nome que aparece no resumo e no PDF.",
        "Número de Contratos, Número de Seguros e Quantidade de Taxas são quantidades.",
        "Produção Comissionada (R$) é o valor total produzido no período, em reais.",
        "Colunas com (R$) são valores em reais. Adiantamento é descontado do total.",
        "Modelo Antigo: % Comissão já está em porcentagem (digite 0,45% ou 0,45). Comissão por Produção "
        f"(Produção × % Comissão) e Comissão Seguros (R$ {VALOR_POR_SEGURO:.0f} por seguro) são calculadas pelo sistema.",
        "Comissão Total (Valor a Receber) = soma dos detalhes menos o Adiantamento (calculada pelo sistema).",
        "O e-mail vai para o E-mail do Parceiro, com cópia para o financeiro, com o PDF anexo.",
    ]})
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        for modelo, aba in ABAS_PAG.items():
            tab = pd.DataFrame(linhas, columns=COLUNAS_PAG_MODELO[modelo]).rename(columns=rotulo_pag)
            tab.to_excel(w, index=False, sheet_name=aba)
            ws = w.sheets[aba]
            for i, col in enumerate(tab.columns, start=1):
                c = ws.cell(row=1, column=i)
                c.font = Font(bold=True)
                c.fill = PatternFill("solid", fgColor="FFF2CC" if col.endswith("(R$)") else "FDE7D3")
                ws.column_dimensions[c.column_letter].width = 34 if col in ("Parceiro", "E-mail do Parceiro") else 18
                formato = FORMATO_RS if col.endswith("(R$)") else "0.00%" if col == "% Comissão" else None
                if formato:
                    for r in range(2, len(tab) + 60):
                        ws.cell(row=r, column=i).number_format = formato
            ws.freeze_panes = "D2"
        instr.to_excel(w, index=False, sheet_name="Como preencher")
        w.sheets["Como preencher"].column_dimensions["A"].width = 130
    return buf.getvalue()


def _celula_pag(cel):
    """Texto da célula como o RH vê: data dd/mm/aaaa, número com vírgula, porcentagem ×100."""
    v = cel.value
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%d/%m/%Y")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if "%" in str(cel.number_format or ""):
            v = v * 100
        return f"{v:.6f}".replace(".", ",")
    return str(v)


def abas_pagamento(arq):
    """[(modelo, nome da aba, tabela)] das abas da planilha. O modelo vem do nome da aba ou das colunas."""
    if arq.name.lower().endswith(".csv"):
        abas = [("CSV", pd.read_csv(arq, dtype=str, keep_default_na=False))]
    else:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(arq.getvalue()), data_only=True)
        abas = []
        for ws in wb.worksheets:
            linhas = [[_celula_pag(c) for c in linha] for linha in ws.iter_rows()]
            if not linhas or not any(linhas[0]):
                continue
            cab = [str(c).strip() for c in linhas[0]]
            abas.append((ws.title, pd.DataFrame([l for l in linhas[1:] if any(l)], columns=cab)))
    saida = []
    for nome, tab in abas:
        tab = padronizar_colunas_pag(tab)
        if "Parceiro" not in tab.columns:
            continue  # ex.: aba Como preencher
        n = _cabecalho(nome)
        if "antigo" in n:
            modelo = "Modelo Antigo"
        elif "novo" in n:
            modelo = "Modelo Novo"
        else:
            modelo = "Modelo Antigo" if "% Comissão" in tab.columns else "Modelo Novo"
        saida.append((modelo, nome, tab))
    return saida


def ler_linha_pagamento(linha, modelo):
    """Converte uma linha da planilha do modelo no dicionário do resumo. Retorna (dados, erros)."""
    v = {campo: str(linha.get(col, "") or "").strip() for col, campo in COLUNAS_PAG_LOTE.items()}
    v = {c: ("" if x.lower() in ("nan", "none", "nat") else x) for c, x in v.items()}
    erros = []
    d = {"modelo": modelo, "parceiro": v["parceiro"], "cnpj": so_digitos(v["cnpj"]), "email": v["email"].lower()}
    for c in VALORES_PAG:
        x = ler_valor(v[c])
        if x is None:
            erros.append(f"{c.replace('_', ' ')} inválido")
        d[c] = round(x or 0.0, 2)
    pct = ler_valor(v["pct_comissao"].replace("%", ""))
    if pct is None:
        erros.append("% Comissão inválido")
    d["pct_comissao"] = pct or 0.0
    for c in ("n_contratos", "n_seguros", "n_taxas"):
        x = ler_valor(v[c])
        if x is None:
            erros.append(f"{c.replace('n_', 'número de ')} inválido")
        d[c] = int(round(x or 0))
    for c in ("inicio", "fim"):
        iso = _data_lote(v[c])
        d[c] = date.fromisoformat(iso) if iso else None
    if not d["inicio"] or not d["fim"]:
        erros.append("período inválido")
    elif d["fim"] < d["inicio"]:
        erros.append("fim do período antes do início")
    if not d["parceiro"]:
        erros.append("sem parceiro")
    if len(d["cnpj"]) != 14:
        erros.append("CNPJ sem 14 dígitos")
    if erro_email(d["email"]):
        erros.append("e-mail inválido")
    for chave, _, _ in MODELOS_PAGAMENTO[modelo]:
        d.setdefault(chave, 0.0)
    d["registro"] = hora_brasilia().strftime("%d/%m/%Y, %H:%M:%S")
    if not erros:
        calcular_pagamento(d)
    else:
        d.setdefault("total", 0.0)
    return d, erros


def pagamento_lote():
    import hashlib

    df = carregar()
    st.caption("Baixe a planilha (uma aba para cada modelo, já com os prestadores ativos), preencha os valores "
               "e envie de volta. Você vê a prévia de cada e-mail e PDF antes de enviar.")
    st.download_button("⬇️ Baixar planilha de pagamentos", lambda: planilha_pagamentos_modelo(df),
                       f"pagamentos_lote_{hora_brasilia():%Y-%m}.xlsx", on_click="ignore",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    arq = st.file_uploader("Planilha preenchida (.xlsx)", type=["xlsx", "csv"], key="pag_lote_arq")
    if arq is None:
        return
    assinatura = hashlib.md5(arq.getvalue()).hexdigest()[:10]
    try:
        abas = abas_pagamento(arq)
    except Exception as e:
        st.error(f"Não consegui ler a planilha: {e}")
        return
    if not abas:
        st.error("Não achei a coluna **Parceiro** em nenhuma aba (use a planilha baixada aqui).")
        return
    itens, avisos = [], []
    for modelo, nome, tab in abas:
        faltam = [rotulo_pag(c) for c in COLUNAS_PAG_MODELO[modelo] if c not in tab.columns]
        estranhas = [c for c in tab.columns if c not in COLUNAS_PAG_LOTE and c and not str(c).startswith("Unnamed")]
        if faltam or estranhas:
            avisos.append(f"Aba **{nome}** ({modelo}): "
                          + (f"faltando {', '.join(faltam)} (lido como zero). " if faltam else "")
                          + (f"não reconhecida(s): {', '.join(map(str, estranhas))} (ignorada)." if estranhas else ""))
        for n, (_, linha) in enumerate(tab.iterrows(), start=2):
            if not str(linha.get("Parceiro", "")).strip():
                continue
            d, erros = ler_linha_pagamento(linha, modelo)
            if not erros and not d["producao"] and not d["total"]:
                continue  # linha sem valores: parceiro sem pagamento neste período
            itens.append({"aba": nome, "linha": n, "d": d, "erros": erros, "chave": f"{assinatura}_{nome}_{n}"})
    for a in avisos:
        st.warning("Confira os cabeçalhos. " + a)
    if not itens:
        st.info("Nenhuma linha com valores. Preencha a produção e as comissões de quem vai receber.")
        return
    contagem = pd.Series([it["d"]["cnpj"] for it in itens]).value_counts()
    for it in itens:
        if it["d"]["cnpj"] and contagem.get(it["d"]["cnpj"], 0) > 1:
            it["erros"].append("parceiro repetido na planilha")
    enviados = st.session_state.setdefault("pag_lote_enviados", {})

    def situacao(it):
        if it["chave"] in enviados:
            return enviados[it["chave"]]
        if it["erros"]:
            return "❌ " + "; ".join(it["erros"])
        d = it["d"]
        if d["producao"] and d["producao"] < d["comissao_producao"]:
            return f"⚠️ Pronto, mas confira: Produção Comissionada ({fmt_brl(d['producao'])}) menor que a comissão"
        return "✅ Pronto para enviar"

    def enviar(it):
        d = dict(it["d"], registro=hora_brasilia().strftime("%d/%m/%Y, %H:%M:%S"))
        try:
            enviar_pagamento(d, resumo_pagamento_pdf(d))
            enviados[it["chave"]] = f"📧 Enviado às {hora_brasilia():%H:%M}"
            return True
        except Exception as e:
            enviados.pop(it["chave"], None)
            st.error(f"{it['d']['parceiro']}: não foi possível enviar ({e}).")
            return False

    st.dataframe(pd.DataFrame([{"Modelo": it["d"]["modelo"].replace("Modelo ", ""), "Linha": it["linha"],
                                "Parceiro": it["d"]["parceiro"], "E-mail": it["d"]["email"],
                                "Total a Receber": fmt_brl(it["d"]["total"]), "Situação": situacao(it)}
                               for it in itens]), hide_index=True, width="stretch")
    validos = [it for it in itens if not it["erros"]]
    st.markdown(f"**{len(validos)}** pronto(s) · total geral **{fmt_brl(sum(it['d']['total'] for it in validos))}**"
                + (f" · {len(itens) - len(validos)} com erro (corrija na planilha e envie de novo)"
                   if len(validos) < len(itens) else ""))

    st.markdown("##### Prévia")
    rotulos = {f"{it['d']['modelo'].replace('Modelo ', '')} · linha {it['linha']} · {it['d']['parceiro']}": it
               for it in validos}
    if rotulos:
        escolha = st.selectbox("Ver o e-mail de", list(rotulos), key=f"pag_lote_prev_{assinatura}")
        it = rotulos[escolha]
        st.html(resumo_pagamento_html(it["d"]))
        b1, b2 = st.columns(2)
        b1.download_button("📄 Baixar PDF deste parceiro", lambda: resumo_pagamento_pdf(it["d"]),
                           nome_pdf_pagamento(it["d"]), mime="application/pdf", on_click="ignore",
                           key=f"pag_lote_pdf_{it['chave']}", width="stretch")
        if it["chave"] in enviados:
            b2.button(enviados[it["chave"]], disabled=True, key=f"pag_lote_um_{it['chave']}", width="stretch")
        elif b2.button("📧 Enviar só para este parceiro", key=f"pag_lote_um_{it['chave']}", width="stretch"):
            if not usa_email():
                st.error("O envio de e-mail não está configurado (Secrets [email]).")
                return
            if enviar(it):
                avisar(f"Resumo de comissionamento enviado para {it['d']['parceiro']} ({it['d']['email']}).", "📧")
                st.rerun()
    pendentes = [it for it in validos if it["chave"] not in enviados]
    copia = ", ".join(cfg_email("copia_pagamentos", COPIA_PAGAMENTO_PADRAO))
    st.caption(f"Cada parceiro recebe o seu resumo no corpo do e-mail e o PDF anexo, com cópia para {copia}.")
    if pendentes and st.button(f"📧 Enviar todos os {len(pendentes)} pendente(s)", type="primary",
                               key=f"pag_lote_env_{assinatura}"):
        if not usa_email():
            st.error("O envio de e-mail não está configurado (Secrets [email]).")
            return
        barra = st.progress(0.0, text="Enviando...")
        ok = 0
        for i, it in enumerate(pendentes, start=1):
            ok += enviar(it)
            barra.progress(i / len(pendentes), text=f"Enviando... {i} de {len(pendentes)}")
        avisar(f"{ok} de {len(pendentes)} resumo(s) de comissionamento enviado(s).", "📧")
        st.rerun()
    elif not pendentes and validos:
        st.success("Todos os resumos desta planilha já foram enviados.")


def pagamentos():
    forma = st.segmented_control("Como enviar", ["📄 Um parceiro", "📊 Planilha (vários parceiros)"],
                                 default="📄 Um parceiro", key="pag_forma", required=True)
    if forma.startswith("📊"):
        pagamento_lote()
    else:
        pagamento_individual()


# Páginas do painel RH: (chave, título no menu, descrição, função)
MENU_RH = [
    ("quadro", "🗂️ Quadro", "Acompanhe cada prestador da entrevista ao início das operações.", quadro_kanban),
    ("novo", "➕ Novo candidato", "Cadastre o candidato e gere o código de acesso.", novo_candidato),
    ("comparativo", "📈 Comparativo", "Ranking e avaliações por vaga.", comparativo),
    ("base", "📋 Base completa", "Todos os registros, com exportação em CSV.", base_completa),
    ("pagamentos", "💰 Pagamentos", "Resumo de comissionamento por e-mail com PDF: um parceiro ou vários pela planilha.", pagamentos),
]


# =============================================================================
# NAVEGAÇÃO
# =============================================================================
html(CSS)
mostrar_aviso()
# O acesso padrão é o do prestador; o RH entra pelo botão discreto do canto ou pelo link ?rh=1.
if "modo" not in st.session_state:
    st.session_state["modo"] = "rh" if st.query_params.get("rh") else "candidato"

if st.session_state["modo"] == "candidato":
    html(CSS_CANDIDATO)
    tela_candidato()
else:
    if st.session_state.get("rh_ok"):
        with st.sidebar:
            html('<div class="marca">🤝 Onboarding</div>')
            menu_rh()
            st.divider()
            st.caption(nome_armazenamento() + " · E-mail do resumo: " + ("ligado" if usa_email() else "desligado"))
            if st.button("↩ Sair do painel RH", key="sair_rh", width="stretch", type="tertiary"):
                for chave in ("rh_ok", "ficha"):
                    st.session_state.pop(chave, None)
                st.session_state["modo"] = "candidato"
                st.rerun()
    else:
        html(CSS_CANDIDATO)
    tela_rh()
