"""Logica do importador Protheus (upload de Pedidos/Solicitacoes exportados
do TOTVS Webapp direto pro Google Sheets). Extraido de main.py pra ficar
livre de dependencia do Streamlit - permite rodar testes automatizados e,
futuramente, um script standalone (agente local) sem precisar de
`streamlit run`.

Mesmas regras de sempre: dedup por chave; ENTREGA e QTD ENTREGUE (data e
quantidade da entrega) prevalecem o que vier no arquivo (mesmo que ja tenha
valor - o arquivo mais recente do Totvs e a fonte de verdade); os demais
campos so preenchem em branco (nunca sobrescrevem o que ja tem valor);
status so muda quando esta "em espera" (branco/Em aprovacao/Pendente) -
EXCETO que ENTREGA ganhar uma data (nesta importacao) sempre forca o
Status pra "ATENDIDO", decisao explicita do usuario, sem excecao mesmo pra
status como EXCLUÍDO DO TOTVS. QTD ENTREGUE e' apenas importado/gravado -
nao influencia o Status."""

import os
import re
import unicodedata
from datetime import datetime

import gspread
import pandas as pd

from comum import FILE_ID, obter_client_gspread, parse_data_br

# Ver comentario equivalente em comum.py (main.py recarrega o modulo se o
# arquivo mudou depois de carregado).
_MTIME_AO_IMPORTAR = os.path.getmtime(__file__)

# Pedido marcado assim (ver detectar_pedidos_excluidos_import) sumiu do
# relatorio do Totvs - a linha fica na planilha (base = fonte de verdade),
# mas nao deve aparecer nem ser considerada em nenhum painel/calculo/consulta
# (decisao explicita do usuario). Filtrado logo na leitura, o mais cedo
# possivel, pra nenhum calculo/filtro/exportacao rio abaixo enxergar essa linha.
STATUS_EXCLUIDO_TOTVS = "EXCLUÍDO DO TOTVS"

ABA_PEDIDOS_IMPORT = "Pedidos"
ABA_SOLICITACOES_IMPORT = "Solicitacoes"
COLUNAS_ASSINATURA_PC = "Dt. Dig.Nota"
COLUNAS_ASSINATURA_SC = "Cod SC. SCM"

MAPA_PEDIDOS_IMPORT = {
    "SOLICITAÇÃO":        {"origem": "Numero da SC",   "tipo": "solicitacao"},
    "PEDIDO":             {"origem": "Numero",          "tipo": "inteiro"},
    "CONDIÇÃO PAGAMENTO": {"origem": "Descricao",       "tipo": "texto"},
    "PAGAMENTO":          {"origem": "Descricao",       "tipo": "pagamento_calc"},
    "DATA PEDIDO":        {"origem": "Data Emissao",    "tipo": "data"},
    "DATA LIBERAÇÃO":     {"origem": "Dt Lib. PC",      "tipo": "data"},
    "PREVISÃO DE ENTREGA":{"origem": "Dt. Entrega",     "tipo": "data"},
    "ENTREGA":            {"origem": "Dt. Dig.Nota",    "tipo": "data"},
    # NF REMESSA fica de fora de proposito - o operador insere manualmente,
    # a importação nunca deve preencher/sobrescrever esse campo.
    "FORNECEDOR":         {"origem": "Nome Fornece",    "tipo": "texto"},
    "GRUPO":              {"origem": "Grupo",           "tipo": "texto"},
    "CENTRO DE CUSTO":    {"origem": "Centro Custo",    "tipo": "centro_custo"},
    "PRODUTO":            {"origem": "Produto",         "tipo": "produto"},
    "DESCRICAO":          {"origem": "Descricao.1",     "tipo": "texto"},
    "UM":                 {"origem": "Unidade",         "tipo": "texto"},
    "QTD":                {"origem": "Quantidade",      "tipo": "numero"},
    # Quantidade ja entregue desse item, segundo o proprio Totvs (cumulativa -
    # cresce a cada nota fiscal digitada contra o mesmo Pedido/Produto).
    # Junto com ENTREGA, e' o outro campo que sempre prevalece o que vier no
    # arquivo (ver processar_arquivo_pc_import).
    "QTD ENTREGUE":       {"origem": "Qtd.Entregue",    "tipo": "numero"},
    "PREÇO UNITÁRIO":     {"origem": "Prc Unitario",    "tipo": "decimal"},
    "VALOR TOTAL":        {"origem": "Vlr.Total",       "tipo": "decimal"},
    # Login do Totvs que emitiu o pedido ("Nome Usuario" do MATA121): o painel
    # Panorama Executivo atribui o pedido ao comprador por ele. Preenche so
    # quando a celula esta em branco (guarda quem criou, nao quem mexeu depois).
    "NOME USUARIO":       {"origem": "Nome Usuario",    "tipo": "texto"},
}
ALIASES_PEDIDOS_IMPORT = {
    "SOLICITAÇÃO": ["SOLICITAÇÃO", "SOLICITACAO"],
    "DATA LIBERAÇÃO": ["DATA LIBERAÇÃO", "DATA LIBERACAO"],
    "PREÇO UNITÁRIO": ["PREÇO UNITÁRIO", "PRECO UNITARIO"],
    "QTD ENTREGUE": ["QTD ENTREGUE", "QUANTIDADE ENTREGUE", "QTD. ENTREGUE"],
}
CAMPOS_MANUAIS_PEDIDOS_IMPORT = ["STATUS", "ENVIO", "LOGISTICA"]
CHAVE_PEDIDOS_IMPORT = ("PEDIDO", "PRODUTO")
# Pedido sem Solicitacao existe (compra lancada direto no Totvs, ex.: 181787)
# e TEM que ser importado - antes a SC era obrigatoria, a linha era descartada
# e o pedido ainda acabava marcado EXCLUIDO DO TOTVS por "nao estar no
# arquivo" (decisao do usuario, 2026-11-12). A chave (PEDIDO, PRODUTO) ja
# descarta linha de rodape/total sem numero.
CAMPOS_OBRIGATORIOS_PEDIDOS_IMPORT = ()
# Campos onde o arquivo do Totvs sempre prevalece (mesmo que a celula ja
# tenha um valor diferente) - o restante dos campos so preenche em branco.
# DATA LIBERACAO tambem: o Totvs troca a Dt Lib. PC quando o pedido e'
# alterado e reaprovado (caso real 181815: 09/11 no painel x 12/11 no Totvs),
# e o campo nao e' editavel no painel - entao o Totvs sempre prevalece
# (decisao do usuario, 2026-11-13).
CAMPOS_SEMPRE_SOBRESCREVE_PEDIDOS_IMPORT = ("ENTREGA", "QTD ENTREGUE", "DATA LIBERAÇÃO")

CABECALHO_SOLICITACOES_IMPORT = [
    "SOLICITAÇÃO", "ITEM SC", "COTAÇÃO", "PEDIDO", "PRODUTO", "DESCRICAO",
    "QTD", "UM", "CENTRO DE CUSTO", "DESC CENTRO DE CUSTO",
    "DATA EMISSAO", "DATA APROVACAO", "FILIAL", "QTD EM PEDIDO", "COD SC SCM",
    "LEGENDA", "CRITICIDADE",
]
MAPA_SOLICITACOES_IMPORT = {
    "SOLICITAÇÃO":          {"origem": "Numero da SC", "tipo": "solicitacao"},
    "ITEM SC":              {"origem": "Item da SC",   "tipo": "texto"},
    "COTAÇÃO":              {"origem": "Num. Cotacao", "tipo": "cotacao"},
    "PEDIDO":               {"origem": "Num. Pedido",  "tipo": "inteiro"},
    "PRODUTO":              {"origem": "Produto",      "tipo": "produto"},
    "DESCRICAO":            {"origem": "Descricao",    "tipo": "texto"},
    "QTD":                  {"origem": "Quantidade",   "tipo": "numero"},
    "UM":                   {"origem": "Unid Medida",  "tipo": "texto"},
    "CENTRO DE CUSTO":      {"origem": "C Custo",      "tipo": "centro_custo"},
    "DESC CENTRO DE CUSTO": {"origem": "Desc C.C.",    "tipo": "texto"},
    "DATA EMISSAO":         {"origem": "DT Emissao",   "tipo": "data"},
    "DATA APROVACAO":       {"origem": "Dt Aprovacao", "tipo": "data"},
    "FILIAL":               {"origem": "Filial",       "tipo": "texto"},
    "QTD EM PEDIDO":        {"origem": "Quant.em Ped", "tipo": "numero"},
    "COD SC SCM":           {"origem": "Cod SC. SCM",  "tipo": "texto"},
    "LEGENDA":              {"origem": "Legenda",      "tipo": "texto"},
    "CRITICIDADE":          {"origem": "Criticidade",  "tipo": "criticidade"},
}
CHAVE_SOLICITACOES_IMPORT = ("SOLICITAÇÃO", "ITEM SC")
CAMPOS_MANUAIS_SOLICITACOES_IMPORT = ["STATUS"]
# LEGENDA e o texto cru do Totvs (ex.: "Solicitacao totalmente atendida") -
# ao contrario do STATUS (que e derivado e protegido de sobrescrita manual,
# ver GATILHO_STATUS_SOLICITACOES_IMPORT), a LEGENDA e so um espelho do que o
# Totvs diz agora - decisao explicita do usuario, 2026-09-30: sempre
# atualizar com a versao mais recente do arquivo do dia, sem excecao.
# CRITICIDADE: o Totvs (MATA110) sempre prevalece quando traz valor (2026-11-23).
CAMPOS_SEMPRE_SOBRESCREVE_SOLICITACOES_IMPORT = ("LEGENDA", "CRITICIDADE")
# PEDIDO espelha o Totvs inclusive quando vem vazio (2026-12-01): Pedido
# excluido no Totvs devolve a SC para cotacao, e o numero antigo preso na aba
# Solicitacoes escondia a SC do painel (ex.: SC 141738 / PC 181293). So limpa
# se o arquivo tiver a coluna de origem e o fallback da aba Pedidos (so
# pedidos ativos) tambem nao achar nada.
CAMPOS_ESPELHO_SOLICITACOES_IMPORT = ("PEDIDO",)


def normalizar_nome_import(nome) -> str:
    return str(nome).upper().strip().replace("Í", "I").replace("Ã", "A")


def normalizar_status_import(texto) -> str:
    texto = str(texto or "").strip().upper()
    texto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in texto if not unicodedata.combining(c))


def limpar_numero_texto_import(valor) -> str:
    txt = str(valor).strip()
    if txt.lower() in ("nan", "none", "nat", ""):
        return ""
    return re.sub(r"\.0$", "", txt)


def valor_e_zero_ou_vazio_import(valor) -> bool:
    txt = str(valor or "").strip()
    return txt == "" or txt.lstrip("0") == ""


def fmt_inteiro_import(valor) -> str:
    if pd.isna(valor) or str(valor).strip() == "":
        return ""
    try:
        return str(int(float(valor)))
    except (ValueError, TypeError):
        return limpar_numero_texto_import(valor)


def fmt_texto_import(valor) -> str:
    if pd.isna(valor):
        return ""
    return str(valor).strip()


def fmt_produto_import(valor) -> str:
    if pd.isna(valor) or str(valor).strip() == "":
        return ""
    return limpar_numero_texto_import(valor).strip().zfill(10)


def fmt_cotacao_import(valor) -> str:
    """Cotação também tem 6 dígitos (ex.: 021073) - o Excel do Totvs entrega
    como número (21073 / 21073.0) e perderia o zero à esquerda. Valor não
    numérico (ex.: "XXXXXX") passa como texto."""
    txt = limpar_numero_texto_import(valor).strip()
    return txt.zfill(6) if txt.isdigit() else txt


def fmt_solicitacao_import(valor) -> str:
    """Numero da Solicitação sempre tem 6 digitos - algumas filiais usam
    numeração baixa com zeros à esquerda (ex: 003419), que um tipo 'inteiro'
    normal perderia ao converter pra int."""
    if pd.isna(valor) or str(valor).strip() == "":
        return ""
    return limpar_numero_texto_import(valor).strip().zfill(6)


def fmt_centro_custo_import(valor) -> str:
    """Centro de Custo tem 4 digitos - o Excel as vezes exporta a coluna
    como numero (float), o que vira "1223.0" num tipo 'texto' comum. So
    limpa o ".0" (sem zfill - nao converte pra int, pra nao arriscar
    derrubar um eventual zero a esquerda de verdade)."""
    if pd.isna(valor) or str(valor).strip() == "":
        return ""
    return limpar_numero_texto_import(valor).strip()


def fmt_numero_import(valor) -> str:
    if pd.isna(valor) or str(valor).strip() == "":
        return ""
    try:
        num = float(valor)
        return str(int(num)) if num.is_integer() else str(num)
    except (ValueError, TypeError):
        return limpar_numero_texto_import(valor)


def fmt_decimal_import(valor) -> str:
    if pd.isna(valor) or str(valor).strip() == "":
        return ""
    try:
        return f"{float(valor):.2f}"
    except (ValueError, TypeError):
        return limpar_numero_texto_import(valor)


def fmt_data_import(valor) -> str:
    if pd.isna(valor) or str(valor).strip() == "":
        return ""
    dt = pd.to_datetime(valor, errors="coerce", dayfirst=True)
    if pd.isna(dt):
        return ""
    return dt.strftime("%d/%m/%Y")


CONDICOES_PAGAMENTO_SEM_MARCADOR_IMPORT = {
    "A VISTA", "ENT +1PARC", "ENT+3PARC", "ENTR + 1 PARC", "PAGO", "VENCIDO",
}


def fmt_pagamento_calc_import(valor) -> str:
    condicao = fmt_texto_import(valor).upper()
    if condicao == "":
        return ""
    if condicao in CONDICOES_PAGAMENTO_SEM_MARCADOR_IMPORT:
        return ""
    return "------"


def fmt_criticidade_import(valor) -> str:
    """Criticidade do MATA110 ("Rotineira", "Emergencial", "Compra Direta",
    "Correcao") no vocabulario da base (ROTINEIRA, EMERGENCIAL, COMPRA
    DIRETA - no singular, correcao do usuario 2026-11-23 -, CORREÇÃO DE PROCESSO) - decisao do usuario, 2026-11-23:
    a Criticidade agora vem do Totvs a cada importacao. Valor desconhecido
    passa em CAIXA ALTA."""
    txt = fmt_texto_import(valor).upper()
    chave = "".join(c for c in unicodedata.normalize("NFD", txt) if unicodedata.category(c) != "Mn")
    chave = " ".join(chave.split())
    if not chave:
        return ""
    if chave.startswith("EMERGENC"):
        return "EMERGENCIAL"
    if chave.startswith("ROTINEIR"):
        return "ROTINEIRA"
    if chave in ("COMPRA DIRETA", "COMPRAS DIRETA", "COMPRAS DIRETAS"):
        return "COMPRA DIRETA"
    if chave.startswith("CORRECAO"):
        return "CORREÇÃO DE PROCESSO"
    return " ".join(txt.split())


FORMATADORES_IMPORT = {
    "inteiro": fmt_inteiro_import,
    "texto": fmt_texto_import,
    "produto": fmt_produto_import,
    "solicitacao": fmt_solicitacao_import,
    "cotacao": fmt_cotacao_import,
    "centro_custo": fmt_centro_custo_import,
    "numero": fmt_numero_import,
    "decimal": fmt_decimal_import,
    "data": fmt_data_import,
    "pagamento_calc": fmt_pagamento_calc_import,
    "criticidade": fmt_criticidade_import,
}

TEXTO_PENDENTE_APROVACAO_IMPORT = "Pendente de Aprovação"

def e_pendente_de_nivel_import(texto) -> bool:
    """"Pendente (Nível 01)", "Pendente (N vel 2)" (acento perdido no export
    do Totvs, caso real 27/10/2026), "Pendente (Nivel 3)"... - qualquer
    pendencia por nivel de alcada, independente da grafia."""
    return normalizar_status_import(texto).startswith("PENDENTE (")


def voltou_para_aprovacao_import(linha_origem) -> bool:
    """Status Aprov do Totvs = pedido em aprovação (Pendente, Pendente
    (Nível N), Em aprovação). Se ele já tinha Aprovação PC no painel, é
    porque voltou pra aprovação depois de aprovado - a data sai e só volta
    na nova aprovação (decisão do usuário, 2026-11-13)."""
    bruto = linha_origem.get("Status Aprov", "")
    if bruto is None or (isinstance(bruto, float) and pd.isna(bruto)):
        return False
    texto = normalizar_status_import(str(bruto))
    return e_pendente_de_nivel_import(texto) or texto in (
        normalizar_status_import("Pendente"), normalizar_status_import("Em aprovação"),
        normalizar_status_import(TEXTO_PENDENTE_APROVACAO_IMPORT),
    )


class _GatilhoPedidosImport(set):
    """Conjunto de status recalculaveis que tambem aceita qualquer
    "PENDENTE (...)" cru ja gravado na base (ver e_pendente_de_nivel)."""
    def __contains__(self, item):
        return set.__contains__(self, item) or e_pendente_de_nivel_import(item)


STATUS_GATILHO_SUBSTITUICAO_IMPORT = _GatilhoPedidosImport({
    normalizar_status_import(""),
    normalizar_status_import("Em aprovação"),
    normalizar_status_import("Pendente"),
    normalizar_status_import(TEXTO_PENDENTE_APROVACAO_IMPORT),
    # Pedido que reaparece num import (a chave bateu = ele existe no arquivo
    # de agora) nunca deve continuar preso em EXCLUÍDO DO TOTVS - isso só
    # acontece quando o arquivo anterior que gerou a exclusão era parcial/
    # filtrado (ex.: relatorio diario mais estreito que o Browse completo do
    # Totvs) e o pedido nunca tinha realmente sumido de lá.
    normalizar_status_import(STATUS_EXCLUIDO_TOTVS),
    # Caso real (30/09/2026): 24 pedidos ficaram presos como "APROVADO" pra
    # sempre, mesmo depois do Totvs reverter pra "Em Aprovação" de verdade
    # (confirmado comparando com um export novo do Totvs) - "Aprovado" não
    # era gatilho, então nenhuma reimportação corrigia de volta. "Aprovado"
    # é só mais um status NATIVO do Totvs (não é algo que o usuário define
    # manualmente por fora), então ele tem que poder ser recalculado dos dois
    # lados (pra frente E pra trás) igual Pendente/Em aprovação - a proteção
    # de quem já foi tratado pelo Agente Pedidos Pagamento continua existindo
    # via ENVIO preenchido (ver barreira em processar_linhas_import), então
    # isso não arrisca desfazer um pedido já enviado.
    normalizar_status_import("Aprovado"),
    # Valores CRUS do Totvs que ja foram gravados na base quando o mapa abaixo
    # nao os conhecia (caso real 15/10/2026: "Pendente (Nivel 2)" ficou como
    # "PENDENTE (NIVEL 2)" e o pedido 181178 nunca virou APROVADO). Sao
    # status nativos do Totvs, nao lancados a mao, entao podem ser recalculados.
    *(normalizar_status_import(f"Pendente (Nível {n})") for n in ("1", "2", "3", "4", "5", "01", "02", "03", "04", "05")),
    normalizar_status_import("S/Aprovador"),
    # Estornado e' status nativo do Totvs (grade 2026-10-27) - recalculavel.
    normalizar_status_import("Estornado"),
})

MAPA_STATUS_APROV_TEXTO_IMPORT = {
    normalizar_status_import("Pendente"): TEXTO_PENDENTE_APROVACAO_IMPORT,
    # "Em aprovação" é só uma grafia alternativa do Totvs pro mesmo estado -
    # sem essa entrada, gravava "EM APROVAÇÃO" como status literal na base,
    # duplicando o conceito de "Pendente de Aprovação" com dois textos
    # diferentes (decisão do usuário 2026-09-28: usar sempre um só).
    normalizar_status_import("Em aprovação"): TEXTO_PENDENTE_APROVACAO_IMPORT,
    normalizar_status_import("Não possui controle de Aprovação"): "Erro",  # decisão do usuário 2026-11-13 (antes APROVADO)
    # Novo vocabulário de "Status Aprov" do MATA121 (decisão explícita do
    # usuário, 2026-10-02 - tabela "PLANILHA DE ATUALIZAÇÃO = NOVO STATUS NO
    # PORTAL SGC"). Valor desconhecido continua passando cru em CAIXA ALTA
    # (fica visível na base em vez de ser mapeado no chute).
    normalizar_status_import("Aprovado - Totalmente Entregue"): "Atendido",  # correção do usuário 2026-10-05: já entregue = ATENDIDO, não APROVADO
    normalizar_status_import("Aprovado - Aguardando Entrega"): "Aprovado",
    normalizar_status_import("Aprovado - Entregue Parcial"): "Entrega Parcial",  # grade 2026-10-27
    normalizar_status_import("Estornado"): "Estornado",  # grade 2026-10-27 (antes BLOQUEADO)
    normalizar_status_import("Pendente (Nível 01)"): TEXTO_PENDENTE_APROVACAO_IMPORT,
    normalizar_status_import("Pendente (Nível 1)"): TEXTO_PENDENTE_APROVACAO_IMPORT,
    normalizar_status_import("Pendente (Nível 02)"): TEXTO_PENDENTE_APROVACAO_IMPORT,
    normalizar_status_import("Pendente (Nível 03)"): TEXTO_PENDENTE_APROVACAO_IMPORT,
    normalizar_status_import("Pendente (Nível 3)"): TEXTO_PENDENTE_APROVACAO_IMPORT,
    normalizar_status_import("Pendente (Nível 2)"): TEXTO_PENDENTE_APROVACAO_IMPORT,
    normalizar_status_import("Pendente (Nível 4)"): TEXTO_PENDENTE_APROVACAO_IMPORT,
    normalizar_status_import("Pendente (Nível 5)"): TEXTO_PENDENTE_APROVACAO_IMPORT,
    normalizar_status_import("Pendente (Nível 04)"): TEXTO_PENDENTE_APROVACAO_IMPORT,
    normalizar_status_import("Pendente (Nível 05)"): TEXTO_PENDENTE_APROVACAO_IMPORT,
    # "Liberado Direto" não é aprovado nem pendente de aprovação - vira ERRO.
    normalizar_status_import("Liberado Direto"): "Erro",
}

# Pedido some do relatorio mais recente do Totvs = provavelmente foi excluido
# la, mas a importacao nunca remove linha da base - sem isso o pedido ficaria
# preso pra sempre com o status antigo, parecendo ainda em aberto.
STATUS_EXCLUIDO_TOTVS_IMPORT = STATUS_EXCLUIDO_TOTVS
# Decisao explicita do usuario, 2026-10-30: o MATA121 traz os ultimos 90
# dias, entao qualquer pedido emitido nesse periodo que nao veio no arquivo
# (e nao tem Entrega) sumiu do Totvs - caso real: 180211, 50 dias, ficou
# preso em ENVIADO AO FORNECEDOR com a janela antiga de 30.
DIAS_JANELA_EXCLUSAO_TOTVS_IMPORT = 90
# Caso real (05/11/2026): um MATA121 com so 2 linhas marcou 1.114 linhas
# como excluidas. Se o arquivo nao traz pelo menos esta fracao das chaves
# da base dentro da janela, ele e parcial/filtrado e a exclusao nao roda.
FRACAO_MINIMA_ARQUIVO_EXCLUSAO_IMPORT = 0.5
# ENTREGA ganhando data (na importacao) sempre forca esse status - decisao
# explicita do usuario, sem excecao mesmo pra status como EXCLUÍDO DO TOTVS.
STATUS_ATENDIDO_IMPORT = "ATENDIDO"
# Solicitacao que ja tem PEDIDO vinculado mas nunca recebeu nenhum STATUS -
# geralmente porque o Pedido foi gerado antes de existir o rastreamento pela
# Legenda do Totvs (ver status_da_legenda_import), entao o relatorio de SC
# atual nem traz mais essa linha. Decisao explicita do usuario, 2026-09-30.
STATUS_PEDIDO_GERADO_SOLICITACOES_IMPORT = "PEDIDO GERADO"
# Quando ha Entrega mas a Qtd Entregue ainda e' menor que a Qtd pedida -
# decisao explicita do usuario, 2026-09-25: com Entrega preenchida, o status
# e' ATENDIDO se Qtd Entregue == Qtd, ou ENTREGA PARCIAL se Qtd Entregue <
# Qtd (nunca o contrario - Entrega sempre implica pelo menos parcial).
STATUS_ENTREGA_PARCIAL_IMPORT = "ENTREGA PARCIAL"
STATUS_TERMINAIS_SEM_REALERTA_IMPORT = {
    normalizar_status_import(STATUS_EXCLUIDO_TOTVS_IMPORT),
    normalizar_status_import("Cancelado"),
    normalizar_status_import("Cancelado Pelo Solicitante"),
    normalizar_status_import("Rejeitado Pelo Aprovador"),
    normalizar_status_import("Rejeitado"),
}

# Decisao explicita do usuario, 2026-09-29: a coluna "Legenda" do relatorio
# de Solicitacoes do Totvs reflete o status real e atual de cada item
# (aprovado/cotando/entregue/etc.) - convertido pro STATUS canonico da aba
# Solicitacoes. Mantem as grafias exatas que o usuario pediu (ex.:
# "REJEITADA", nao "REJEITADO" - esse ultimo e' um status DIFERENTE,
# lancado a mao por atualizar_pendencias_abertas.py/Portal do Comprador,
# ver GATILHO_STATUS_SOLICITACOES_IMPORT).
MAPA_LEGENDA_STATUS_IMPORT = {
    # Grade de status atualizada pelo usuario em 2026-10-27 (tabela
    # "PLANILHA = NOMENCLATURA PAINEL"). Chaves sem acento/maiusculas.
    "INTEGRACAO MODULO GESTAO DE CONTRATOS": "CONTRATO",
    "SOLICITACAO BLOQUEADA": "BLOQUEADA",
    "SOLICITACAO EM PROCESSO DE COTACAO": "EM COTAÇÃO",
    "SOLICITACAO ENCERRADA NA COTACAO": "REJEITADA",
    "SOLICITACAO PARCIALMENTE ATENDIDA": "PARCIALMENTE ATENDIDO",
    "SOLICITACAO PENDENTE": "AGUARDANDO COTAÇÃO",
    "SOLICITACAO REJEITADA": "REJEITADO",
    "SOLICITACAO TOTALMENTE ATENDIDA": "ATENDIDO",
}
# So recalcula o STATUS quando o valor atual e' um dos que essa propria
# importacao gera (ou esta em branco) - protege status manuais lancados por
# OUTRO pipeline (REJEITADO/CONTRATO/REVISAR, ver atualizar_pendencias_
# abertas.py e Portal do Comprador) de serem sobrescritos so por a
# Solicitacao ter reaparecido num import comum.
GATILHO_STATUS_SOLICITACOES_IMPORT = {normalizar_status_import(v) for v in (
    "",
    # gerados por este import (grade nova, 2026-10-27)
    "BLOQUEADA", "EM COTAÇÃO", "REJEITADA", "PARCIALMENTE ATENDIDO", "AGUARDANDO COTAÇÃO", "ATENDIDO",
    # grade antiga - ainda na base, migram pro valor novo no proximo import
    "PENDENTE", "PARCIALMENTE ATENDIDA", "ATENDIDA",
)}
# CONTRATO e REJEITADO tambem sao lancados a mao (Portal do Comprador/
# atualizar_pendencias_abertas.py) - ficam FORA do gatilho pra continuarem
# protegidos: o import pode escrever esses valores, mas nunca os desfaz.


def status_da_legenda_import(linha_origem) -> str:
    """Traduz a coluna "Legenda" do relatorio de Solicitacoes do Totvs pro
    STATUS canonico da aba Solicitacoes (ver MAPA_LEGENDA_STATUS_IMPORT).
    Legenda desconhecida/em branco devolve "" (nao mexe no status atual)."""
    bruto = fmt_texto_import(linha_origem.get("Legenda", ""))
    return MAPA_LEGENDA_STATUS_IMPORT.get(normalizar_status_import(bruto), "")

# A Criticidade "COMPRA DIRETA" mora na aba Solicitacoes (coluna CRITICIDADE,
# alimentada por fora - aba Criticidade_Solicitacoes/formula, nao pelo
# importador). Decisao explicita do usuario: quando a Solicitacao de um
# Pedido tem essa criticidade, o STATUS do Pedido deve espelhar "COMPRA
# DIRETA" na aba Pedidos - sempre prevalece, mesmo sobre um status ja
# preenchido (ex.: ATENDIDO, ou os que o agente_pedidos_pagamento grava:
# ENVIADO AO FINANCEIRO/ENVIADO AO FORNECEDOR).
# A fonte externa que alimenta CRITICIDADE as vezes grava no plural
# ("COMPRAS DIRETA") - visto ao vivo, 2026-09-30: SC 141457/PC 179785, as
# 1.576 linhas com essa criticidade na base estavam TODAS no plural, entao a
# sincronizacao nunca disparava pra nenhuma delas (comparacao exata so
# aceitava o singular). Aceita as duas grafias na leitura; o valor GRAVADO
# em Pedidos.STATUS continua sempre singular (STATUS_COMPRA_DIRETA_IMPORT),
# pra nao mudar a opcao que ja existe no dropdown do Portal (main.py).
CRITICIDADES_COMPRA_DIRETA_IMPORT = {"COMPRA DIRETA", "COMPRAS DIRETA"}
STATUS_COMPRA_DIRETA_IMPORT = "COMPRA DIRETA"
# Pedido cuja Condição de Pagamento é "PAGO" já foi quitado na compra - é
# compra direta (decisão explícita do usuário, 2026-10-16).
CONDICAO_PAGAMENTO_COMPRA_DIRETA_IMPORT = "PAGO"


# Pedidos emitidos por esses usuarios do Totvs ("Nome Usuario" do MATA121) sao
# CONTRATO - decisao explicita do usuario, 2026-10-08 ("todos os pedidos que
# tiverem o nome de biancageissler, colocar status de CONTRATO em todos os
# apps"). Vale pra linha nova e pra linha existente, sobrepondo o status que
# ela tinha (inclusive ATENDIDO/ENVIADO). O Nome Usuario so existe no arquivo
# do Totvs (a aba Pedidos nao guarda), entao a regra roda no import.
USUARIOS_PEDIDO_CONTRATO_IMPORT = {"BIANCAGEISSLER"}
STATUS_CONTRATO_PEDIDO_IMPORT = "CONTRATO"


# Pedidos emitidos por esse usuario (comprador) sao COMPRA DIRETA - decisao
# explicita do usuario, 2026-10-16 ("todos os pedidos que o comprador for
# aprendiz.compras"). Mesma regra de Compra Direta de sempre: Entrega
# preenchida (ATENDIDO) prevalece e CONTRATO nunca e' sobrescrito.
USUARIOS_PEDIDO_COMPRA_DIRETA_IMPORT = {"APRENDIZCOMPRAS"}


# Item de Pedido com preço unitário ou quantidade ZERADOS = ERRO (decisão
# explícita do usuário, 2026-10-29). Só vale zero explícito: campo em branco
# ou não numérico nunca dispara (Solicitação "em cotação" não tem preço).
# NÃO prevalece sobre COMPRA DIRETA (decisão do usuário, 2026-10-29: compra
# direta está acima de ERRO), nem sobre CONTRATO, nem sobre ENTREGA
# preenchida (ATENDIDO).
STATUS_ERRO_VALOR_ZERADO_IMPORT = "ERRO"


def numero_para_float_import(valor):
    """Converte número vindo do arquivo (float/int) ou da planilha ("R$ 343,29",
    "1.234,50", "343.29", "0") em float. Devolve None se vazio/não numérico."""
    if valor is None:
        return None
    if isinstance(valor, (int, float)):
        return None if pd.isna(valor) else float(valor)
    txt = str(valor).replace("R$", "").replace(" ", " ").strip()
    if txt == "" or txt.lower() == "nan":
        return None
    if "," in txt:
        txt = txt.replace(".", "").replace(",", ".")
    try:
        return float(txt)
    except ValueError:
        return None


def tem_valor_zerado_import(quantidade, preco_unitario) -> bool:
    return any(numero_para_float_import(v) == 0 for v in (quantidade, preco_unitario))


def _usuario_normalizado_import(linha_origem) -> str:
    return "".join(c for c in normalizar_status_import(linha_origem.get("Nome Usuario", "")) if c.isalnum())


def status_forcado_por_usuario_import(linha_origem):
    # NF (Num da Nota + Dt. Dig.Nota) prevalece sobre qualquer status forcado
    # (decisão explícita do usuário, 2026-10-28): depois de inserida, não se altera.
    if nf_completa_import(linha_origem):
        return None
    usuario = _usuario_normalizado_import(linha_origem)
    if usuario in USUARIOS_PEDIDO_CONTRATO_IMPORT:
        return STATUS_CONTRATO_PEDIDO_IMPORT
    sem_entrega = not fmt_data_import(linha_origem.get("Dt. Dig.Nota", ""))
    if usuario in USUARIOS_PEDIDO_COMPRA_DIRETA_IMPORT and sem_entrega:
        return STATUS_COMPRA_DIRETA_IMPORT
    if sem_entrega and tem_valor_zerado_import(linha_origem.get("Quantidade"), linha_origem.get("Prc Unitario")):
        return STATUS_ERRO_VALOR_ZERADO_IMPORT
    return None


def nf_completa_import(linha_origem) -> bool:
    """Dt. Dig.Nota E Num da Nota preenchidos no relatório do Totvs."""
    return bool(fmt_texto_import(linha_origem.get("Dt. Dig.Nota", "")) and fmt_texto_import(linha_origem.get("Num da Nota", "")))


def atendido_confirmado_import(linha_origem) -> bool:
    """Num da Nota + Dt. Dig.Nota preenchidos = ATENDIDO. Decisão explícita do
    usuário (2026-10-28): a NF digitada prevalece sobre todas as demais
    informações e status do sistema (inclusive "Status Aprov" do Totvs) e,
    depois de inserida, o status não se altera mais. Substitui a regra dos 3
    fatores de 2026-10-05, que também exigia "Aprovado - Totalmente Entregue"."""
    return nf_completa_import(linha_origem)


def valor_status_origem_import(linha_origem) -> str:
    """Decisão explícita do usuário, 2026-09-28: confirma o status de
    aprovação SÓ pela coluna "Status Aprov" do relatório do Totvs (voltou
    atrás de uma tentativa de usar "Dt Lib. PC"/Data Liberação como sinal -
    essa data vinha preenchida mesmo com pedido ainda pendente, gerando
    falso positivo de aprovação).

    Barreira adicional (30/09/2026, caso real: 180774/180825/180826/180831/
    180832/180833/180841/180857 e outros - confirmados pelo usuário como
    "ainda não foram aprovados" mesmo o Totvs reportando "Status Aprov" =
    Aprovado): isso é o problema OPOSTO ao de 2026-09-28 - aqui a data não é
    usada como sinal POSITIVO de aprovação (o que causava falso positivo),
    só como BARREIRA - pedido sem "Dt Lib. PC" preenchida nunca pode virar
    "Aprovado", mesmo que o texto do Totvs diga isso (sinal de que a
    aprovação ainda não foi de fato confirmada/finalizada no sistema deles).
    Não afeta nenhum outro status (Pendente/Em aprovação continuam como
    estão, só "Aprovado" sem data vira "Pendente de Aprovação")."""
    bruto = fmt_texto_import(linha_origem.get("Status Aprov", ""))
    valor = MAPA_STATUS_APROV_TEXTO_IMPORT.get(normalizar_status_import(bruto), bruto)
    if e_pendente_de_nivel_import(bruto):
        valor = TEXTO_PENDENTE_APROVACAO_IMPORT
    valor = valor.upper()

    # Regra dos 3 fatores (decisão explícita do usuário, 2026-10-05): ATENDIDO
    # só com Dt. Dig.Nota + Num da Nota + Status Aprov "Aprovado - Totalmente
    # Entregue". Aqui o 3º fator já é o próprio texto (só ele vira ATENDIDO);
    # faltando a data da NF ou o número da NF, o pedido NÃO está atendido e
    # volta a ser tratado como APROVADO (a barreira de Dt Lib. PC abaixo ainda vale).
    if normalizar_status_import(valor) == normalizar_status_import(STATUS_ATENDIDO_IMPORT) and not nf_completa_import(linha_origem):
        # Decisão do usuário 2026-11-13: "Totalmente Entregue" sem a NF
        # completa é ERRO (antes voltava a APROVADO).
        valor = "ERRO"

    if normalizar_status_import(valor) == normalizar_status_import("Aprovado") and not fmt_texto_import(linha_origem.get("Dt Lib. PC", "")):
        return TEXTO_PENDENTE_APROVACAO_IMPORT.upper()

    return valor


def _para_float_status_import(valor_str):
    """Converte um valor de QTD/QTD ENTREGUE (ja como string) pra float, ou
    None se vazio/nao numerico - usado so pra decidir entre ATENDIDO e
    ENTREGA PARCIAL, nunca pra gravar de volta na planilha."""
    txt = str(valor_str).strip().replace(",", ".")
    if not txt:
        return None
    try:
        return float(txt)
    except ValueError:
        return None


def status_por_entrega_import(qtd_str, qtd_entregue_str) -> str:
    """Decide entre ATENDIDO e ENTREGA PARCIAL comparando Qtd pedida com Qtd
    entregue (ambas strings já como estão na planilha/arquivo). Se não der
    pra comparar (falta uma das duas, ou não é número), assume ATENDIDO -
    mesmo comportamento de antes dessa distinção existir."""
    qtd = _para_float_status_import(qtd_str)
    qtd_entregue = _para_float_status_import(qtd_entregue_str)
    if qtd is not None and qtd_entregue is not None and qtd_entregue < qtd:
        return STATUS_ENTREGA_PARCIAL_IMPORT
    return STATUS_ATENDIDO_IMPORT


def construir_lookup_campo_import(campos: list, aliases: dict) -> dict:
    lookup = {}
    for campo in campos:
        for alt in [campo] + aliases.get(campo, []):
            lookup[normalizar_nome_import(alt)] = campo
    return lookup


def resolver_coluna_real_import(cabecalho_real: list, campo: str, aliases: dict):
    normalizado = {normalizar_nome_import(c): c for c in cabecalho_real}
    for alt in [campo] + aliases.get(campo, []):
        achado = normalizado.get(normalizar_nome_import(alt))
        if achado:
            return achado
    return None


def carregar_indice_existentes_import(worksheet, campos_chave, aliases):
    valores = worksheet.get_all_values()
    if not valores:
        return {}, []
    cabecalho_real = valores[0]
    indices = {}
    for campo in campos_chave:
        col_real = resolver_coluna_real_import(cabecalho_real, campo, aliases)
        if not col_real:
            return {}, cabecalho_real
        indices[campo] = cabecalho_real.index(col_real)

    n_cols = len(cabecalho_real)
    indice = {}
    for i, linha in enumerate(valores[1:], start=2):
        linha_pad = linha + [""] * (n_cols - len(linha))
        partes = []
        for campo in campos_chave:
            valor = linha_pad[indices[campo]]
            valor_limpo = limpar_numero_texto_import(valor)
            if campo == "PRODUTO" and valor.strip():
                valor_limpo = valor_limpo.zfill(10)
            elif campo == "SOLICITAÇÃO" and valor.strip():
                valor_limpo = valor_limpo.zfill(6)
            partes.append(valor_limpo)
        chave = tuple(partes)
        if not all(chave):
            continue
        indice[chave] = {"row_num": i, "valores": dict(zip(cabecalho_real, linha_pad))}
    return indice, cabecalho_real


ABA_DADOS_TOTVS_IMPORT = "Listagem do Browse"


def aba_de_dados_totvs_import(arquivo):
    """O export do Totvs traz os dados na aba "Listagem do Browse". Caso real
    (27/10/2026): o arquivo chegou com uma aba "Planilha1" (tabela de status)
    na frente - ler a 1a aba fazia o arquivo nao ser reconhecido. Usa a aba
    pelo nome; sem ela, a 1a aba (formato antigo)."""
    try:
        if hasattr(arquivo, "seek"):
            nomes = pd.ExcelFile(arquivo).sheet_names
        else:
            with pd.ExcelFile(arquivo) as planilha:  # caminho: fecha o arquivo (senao trava o move no Windows)
                nomes = planilha.sheet_names
    except Exception:
        return 0
    finally:
        if hasattr(arquivo, "seek"):
            arquivo.seek(0)
    return ABA_DADOS_TOTVS_IMPORT if ABA_DADOS_TOTVS_IMPORT in nomes else 0


def detectar_tipo_arquivo_import(arquivo):
    arquivo.seek(0)
    try:
        amostra = pd.read_excel(arquivo, sheet_name=aba_de_dados_totvs_import(arquivo), header=1, nrows=1)
    except Exception:
        return None
    finally:
        arquivo.seek(0)
    colunas = set(amostra.columns.astype(str))
    if COLUNAS_ASSINATURA_PC in colunas:
        return "PC"
    if COLUNAS_ASSINATURA_SC in colunas:
        return "SC"
    return None


def processar_linhas_import(df_origem, mapa, cabecalho_destino, aliases, campos_manuais,
                             campos_chave, indice_existentes, campo_status=None,
                             calcular_status=None, gatilho_status=None, campos_obrigatorios=(),
                             campos_sempre_sobrescreve=(), correcao_descricao=None,
                             mapa_pedidos_por_produto=None, confirma_atendido=None,
                             status_forcado=None, campos_espelho=()):
    lookup_campo = construir_lookup_campo_import(list(mapa.keys()) + campos_manuais, aliases)
    col_status = resolver_coluna_real_import(cabecalho_destino, campo_status, {}) if campo_status else None

    novas_linhas = []
    atualizacoes = []
    chaves_deste_arquivo = set()
    duplicadas = 0
    linhas_atualizadas = 0

    for _, linha_origem in df_origem.iterrows():
        valores_por_campo = {
            campo_tela: FORMATADORES_IMPORT[config["tipo"]](linha_origem.get(config["origem"], ""))
            for campo_tela, config in mapa.items()
        }

        if mapa_pedidos_por_produto and not valores_por_campo.get("PEDIDO", ""):
            # O relatorio de Solicitacoes do Totvs nem sempre traz o Num.
            # Pedido preenchido mesmo quando o Pedido ja foi gerado (visto ao
            # vivo: SC 140965/140963, Pedido ja ATENDIDO na aba Pedidos, e a
            # propria Solicitacao nunca recebeu essa referencia de volta no
            # Totvs) - usa a aba Pedidos (cruzando por Solicitação+Produto,
            # fonte mais confiavel) como fallback so quando o arquivo nao
            # trouxe nada.
            pedido_fallback = mapa_pedidos_por_produto.get(
                (valores_por_campo.get("SOLICITAÇÃO", ""), valores_por_campo.get("PRODUTO", ""))
            )
            if pedido_fallback:
                valores_por_campo["PEDIDO"] = pedido_fallback

        if correcao_descricao and "DESCRICAO" in valores_por_campo:
            # O relatorio "Listagem do Browse" de Pedidos do proprio Totvs as
            # vezes repete a Descricao do primeiro item quando varias
            # Solicitacoes diferentes sao consolidadas num mesmo Pedido -
            # visto ao vivo no PEDIDO 180032 (7 itens bem diferentes, todos
            # com a Descricao do primeiro). A aba Solicitacoes vem de um
            # relatorio Totvs diferente que nao tem esse problema, entao e'
            # a fonte mais confiavel pra Descricao quando disponivel.
            descricao_correta = correcao_descricao.get(
                (valores_por_campo.get("SOLICITAÇÃO", ""), valores_por_campo.get("PRODUTO", ""))
            )
            if descricao_correta:
                valores_por_campo["DESCRICAO"] = descricao_correta

        if any(valor_e_zero_ou_vazio_import(valores_por_campo.get(c, "")) for c in campos_obrigatorios):
            duplicadas += 1
            continue

        chave = tuple(valores_por_campo.get(c, "") for c in campos_chave)
        if not all(chave) or chave in chaves_deste_arquivo:
            duplicadas += 1
            continue

        if chave in indice_existentes:
            chaves_deste_arquivo.add(chave)
            info = indice_existentes[chave]
            valores_atuais = info["valores"]
            alterou = False
            entrega_definida_agora = False

            for campo_tela, config_campo in mapa.items():
                col_real = resolver_coluna_real_import(cabecalho_destino, campo_tela, aliases)
                if not col_real:
                    continue
                valor_atual = valores_atuais.get(col_real, "").strip()
                novo_valor = valores_por_campo.get(campo_tela, "")
                if campo_tela == "DATA LIBERAÇÃO" and valor_atual and voltou_para_aprovacao_import(linha_origem):
                    atualizacoes.append((info["row_num"], cabecalho_destino.index(col_real) + 1, ""))
                    alterou = True
                    continue
                if campo_tela in campos_espelho and config_campo["origem"] in df_origem.columns:
                    if novo_valor != valor_atual:
                        atualizacoes.append((info["row_num"], cabecalho_destino.index(col_real) + 1, novo_valor))
                        alterou = True
                    continue
                if campo_tela in campos_sempre_sobrescreve:
                    # Campos onde o arquivo do Totvs sempre prevalece, mesmo
                    # se ja tiver um valor diferente - nao sao mais editaveis
                    # a mao (ver campos_permitidos_compras), entao nao ha
                    # risco de sobrescrever uma correcao manual do operador.
                    if novo_valor and novo_valor != valor_atual:
                        atualizacoes.append((info["row_num"], cabecalho_destino.index(col_real) + 1, novo_valor))
                        alterou = True
                        if campo_tela == "ENTREGA":
                            entrega_definida_agora = True
                else:
                    # Todo o resto (incl. os demais campos de data, como
                    # Previsão De Entrega, que o operador ainda edita a mao) so
                    # preenche quando esta em branco - nunca sobrescreve o que
                    # ja tem valor.
                    if valor_atual:
                        continue
                    if novo_valor:
                        atualizacoes.append((info["row_num"], cabecalho_destino.index(col_real) + 1, novo_valor))
                        alterou = True

            # Barreira extra (30/09/2026, caso real: pedido 179937 e outros
            # 10 - ver investigacao em project_agente_pedidos_pagamento.md):
            # ENVIO preenchido e' prova inequivoca de que o Agente Pedidos
            # Pagamento ja tratou esse pedido (criou rascunho/enviou e-mail) -
            # mesmo que o STATUS atual por algum motivo bata com o gatilho
            # (ex.: um valor em branco reintroduzido por engano), a
            # importacao nunca deve recalcular o STATUS por cima disso.
            col_envio = resolver_coluna_real_import(cabecalho_destino, "ENVIO", {})
            envio_ja_preenchido = bool(col_envio and valores_atuais.get(col_envio, "").strip())

            if col_status and calcular_status and not envio_ja_preenchido:
                atual_status = normalizar_status_import(valores_atuais.get(col_status, ""))
                if atual_status in gatilho_status:
                    novo_status = calcular_status(linha_origem)
                    if novo_status and normalizar_status_import(novo_status) != atual_status:
                        atualizacoes.append((info["row_num"], cabecalho_destino.index(col_status) + 1, novo_status))
                        alterou = True

            # ENTREGA ganhando data (nesta importacao) sempre forca esse
            # status - decisao explicita do usuario, sem excecao mesmo pra
            # status como EXCLUÍDO DO TOTVS. So reavalia quando ENTREGA
            # acabou de ser gravada NESTA importacao (nao a cada ciclo) -
            # senao um Status corrigido a mao pelo gestor seria desfeito no
            # proximo import so por causa de um ENTREGA antigo que nunca mudou.
            if col_status and entrega_definida_agora and (confirma_atendido is None or confirma_atendido(linha_origem)):
                atual_status_norm = normalizar_status_import(valores_atuais.get(col_status, ""))
                if atual_status_norm != normalizar_status_import(STATUS_ATENDIDO_IMPORT):
                    atualizacoes.append((info["row_num"], cabecalho_destino.index(col_status) + 1, STATUS_ATENDIDO_IMPORT))
                    alterou = True

            # NF digitada (Num da Nota + Dt. Dig.Nota) prevalece sobre tudo,
            # inclusive a barreira de ENVIO e o status que o Totvs reporta
            # (decisão explícita do usuário, 2026-10-28).
            if col_status and nf_completa_import(linha_origem):
                coluna_status_nf = cabecalho_destino.index(col_status) + 1
                if normalizar_status_import(valores_atuais.get(col_status, "")) != normalizar_status_import(STATUS_ATENDIDO_IMPORT):
                    atualizacoes[:] = [a for a in atualizacoes if not (a[0] == info["row_num"] and a[1] == coluna_status_nf)]
                    atualizacoes.append((info["row_num"], coluna_status_nf, STATUS_ATENDIDO_IMPORT))
                    alterou = True

            # Status forcado por regra de negocio (ex.: usuario do Totvs ->
            # CONTRATO): sobrepoe qualquer outro calculo acima, inclusive a
            # barreira de ENVIO. Tira atualizacoes anteriores da mesma celula
            # pra nao gravar duas vezes.
            if col_status and status_forcado:
                alvo_forcado = status_forcado(linha_origem)
                if alvo_forcado and normalizar_status_import(valores_atuais.get(col_status, "")) != normalizar_status_import(alvo_forcado):
                    coluna_status_num = cabecalho_destino.index(col_status) + 1
                    atualizacoes[:] = [a for a in atualizacoes if not (a[0] == info["row_num"] and a[1] == coluna_status_num)]
                    atualizacoes.append((info["row_num"], coluna_status_num, alvo_forcado))
                    alterou = True

            if alterou:
                linhas_atualizadas += 1
            else:
                duplicadas += 1
            continue

        chaves_deste_arquivo.add(chave)
        linha_final = [valores_por_campo.get(lookup_campo.get(normalizar_nome_import(c)), "") for c in cabecalho_destino]
        if col_status and calcular_status:
            novo_status = calcular_status(linha_origem)
            if novo_status:
                linha_final[cabecalho_destino.index(col_status)] = novo_status
        if col_status and valores_por_campo.get("ENTREGA", "") and (confirma_atendido is None or confirma_atendido(linha_origem)):
            linha_final[cabecalho_destino.index(col_status)] = STATUS_ATENDIDO_IMPORT
        if col_status and nf_completa_import(linha_origem):
            linha_final[cabecalho_destino.index(col_status)] = STATUS_ATENDIDO_IMPORT
        if col_status and status_forcado:
            alvo_forcado = status_forcado(linha_origem)
            if alvo_forcado:
                linha_final[cabecalho_destino.index(col_status)] = alvo_forcado
        novas_linhas.append(linha_final)

    return novas_linhas, atualizacoes, duplicadas, linhas_atualizadas, chaves_deste_arquivo


def detectar_pedidos_excluidos_import(indice_existentes, chaves_deste_arquivo, cabecalho_real):
    """Varre a base atual de Pedidos e marca como STATUS_EXCLUIDO_TOTVS_IMPORT
    quem: (1) tem Emissão Pc dentro da janela dos ultimos N dias, (2) ainda
    nao tem Entrega preenchida (senao sumir do relatorio de pedidos em aberto
    e esperado, nao indicio de exclusao), (3) o status atual nao e ja um
    status terminal, e (4) nao veio no arquivo importado agora."""
    col_status = resolver_coluna_real_import(cabecalho_real, "STATUS", {})
    col_data_pedido = resolver_coluna_real_import(cabecalho_real, "DATA PEDIDO", {})
    col_entrega = resolver_coluna_real_import(cabecalho_real, "ENTREGA", {})
    if not col_status or not col_data_pedido:
        return []

    hoje = datetime.now().date()
    atualizacoes = []
    na_janela = 0
    for info in indice_existentes.values():
        data_pedido = parse_data_br(info["valores"].get(col_data_pedido, ""))
        if data_pedido is not None and (hoje - data_pedido).days <= DIAS_JANELA_EXCLUSAO_TOTVS_IMPORT:
            na_janela += 1
    if na_janela and len(chaves_deste_arquivo) < FRACAO_MINIMA_ARQUIVO_EXCLUSAO_IMPORT * na_janela:
        return []
    for chave, info in indice_existentes.items():
        if chave in chaves_deste_arquivo:
            continue

        valores = info["valores"]
        if col_entrega and limpar_numero_texto_import(valores.get(col_entrega, "")).strip():
            continue

        status_atual = normalizar_status_import(valores.get(col_status, ""))
        if status_atual in STATUS_TERMINAIS_SEM_REALERTA_IMPORT:
            continue

        data_pedido = parse_data_br(valores.get(col_data_pedido, ""))
        if not data_pedido or (hoje - data_pedido).days > DIAS_JANELA_EXCLUSAO_TOTVS_IMPORT:
            continue

        atualizacoes.append((info["row_num"], cabecalho_real.index(col_status) + 1, STATUS_EXCLUIDO_TOTVS_IMPORT))
    return atualizacoes


def detectar_pedidos_duplicados_import(worksheet) -> list[dict]:
    """Varre a aba Pedidos inteira procurando (PEDIDO, PRODUTO) que aparece em
    mais de uma linha - sinal de que duas importações rodaram quase ao mesmo
    tempo (ex.: o agente em segundo plano e um upload manual pelo Portal) e
    cada uma viu a chave como "ainda não existe" antes da outra terminar de
    gravar (carregar_indice_existentes_import só guarda a ÚLTIMA linha de
    cada chave - se já tem duplicata na base, a primeira cópia fica invisível
    pro índice e nunca mais recebe atualização de campo, mesmo em blank, ver
    caso real Pedido 180291/180297/180299/180301).

    IMPORTANTE: (PEDIDO, PRODUTO) repetido nem sempre é duplicata de import -
    o Totvs pode legitimamente ter mais de uma linha pro mesmo Pedido+Produto
    quando o Pedido consolida Solicitações diferentes (SCs diferentes, cada
    uma com sua própria Quantidade). Visto ao vivo, 2026-09-30: 38 dos 71
    casos reportados tinham SOLICITAÇÃO e/ou QTD diferentes entre as linhas -
    são pedidos distintos, não cópias acidentais, e apagar qualquer um deles
    perderia quantidade/valor real. Só entra no relatório quando TODAS as
    linhas da chave têm a mesma SOLICITAÇÃO e a mesma QTD (aí sim é cópia
    acidental da mesma linha).

    Só relata pra revisão humana - NUNCA apaga linha sozinho (é uma ação
    sensível, o usuário decide qual cópia manter). Devolve uma lista de
    dicts, um por chave duplicada: {"pedido", "produto", "linhas" (números
    de linha na planilha, 1-based), "fornecedor", "status"}."""
    valores = worksheet.get_all_values()
    if not valores:
        return []
    cabecalho_real = valores[0]
    col_pedido = resolver_coluna_real_import(cabecalho_real, "PEDIDO", {})
    col_produto = resolver_coluna_real_import(cabecalho_real, "PRODUTO", {})
    col_forn = resolver_coluna_real_import(cabecalho_real, "FORNECEDOR", {})
    col_status = resolver_coluna_real_import(cabecalho_real, "STATUS", {})
    col_sol = resolver_coluna_real_import(cabecalho_real, "SOLICITAÇÃO", ALIASES_PEDIDOS_IMPORT)
    col_qtd = resolver_coluna_real_import(cabecalho_real, "QTD", {})
    if not col_pedido or not col_produto:
        return []
    idx_pedido = cabecalho_real.index(col_pedido)
    idx_produto = cabecalho_real.index(col_produto)
    idx_forn = cabecalho_real.index(col_forn) if col_forn else None
    idx_status = cabecalho_real.index(col_status) if col_status else None
    idx_sol = cabecalho_real.index(col_sol) if col_sol else None
    idx_qtd = cabecalho_real.index(col_qtd) if col_qtd else None

    linhas_por_chave: dict[tuple[str, str], list[int]] = {}
    for i, linha in enumerate(valores[1:], start=2):
        pedido = limpar_numero_texto_import(linha[idx_pedido]) if idx_pedido < len(linha) else ""
        produto = fmt_produto_import(linha[idx_produto]) if idx_produto < len(linha) else ""
        if not pedido or not produto:
            continue
        linhas_por_chave.setdefault((pedido, produto), []).append(i)

    def _mesma_solicitacao_e_qtd(linhas: list[int]) -> bool:
        if idx_sol is None or idx_qtd is None:
            return True
        referencia = None
        for numero_linha in linhas:
            linha = valores[numero_linha - 1]
            sol = linha[idx_sol].strip() if idx_sol < len(linha) else ""
            qtd = linha[idx_qtd].strip() if idx_qtd < len(linha) else ""
            if referencia is None:
                referencia = (sol, qtd)
            elif (sol, qtd) != referencia:
                return False
        return True

    duplicados = []
    for (pedido, produto), linhas in linhas_por_chave.items():
        if len(linhas) <= 1:
            continue
        if not _mesma_solicitacao_e_qtd(linhas):
            continue
        primeira = valores[linhas[0] - 1]
        duplicados.append({
            "pedido": pedido,
            "produto": produto,
            "linhas": linhas,
            "fornecedor": primeira[idx_forn].strip() if idx_forn is not None and idx_forn < len(primeira) else "",
            "status": primeira[idx_status].strip() if idx_status is not None and idx_status < len(primeira) else "",
        })
    return duplicados


def aplicar_no_google_sheets_import(worksheet, novas_linhas, atualizacoes):
    if novas_linhas:
        worksheet.append_rows(novas_linhas, value_input_option="RAW")
    if atualizacoes:
        celulas = [gspread.Cell(row, col, valor) for row, col, valor in atualizacoes]
        worksheet.update_cells(celulas, value_input_option="RAW")


def sincronizar_status_compra_direta_import(spreadsheet) -> int:
    """Espelha em STATUS (aba Pedidos) quando a Solicitação daquele Pedido
    tem CRITICIDADE = "COMPRA DIRETA" na aba Solicitacoes, ou quando a linha
    do Pedido tem CONDIÇÃO PAGAMENTO = "PAGO" - decisão
    explícita do usuário: sempre prevalece, sobrescrevendo qualquer outro
    STATUS que a linha já tivesse - EXCETO quando o Pedido já tem ENTREGA
    preenchida (decisão explícita do usuário, 2026-09-24: "ATENDIDO impera
    sobre todos os outros status" - Entrega registrada significa NF
    classificada e entrega realizada, isso nunca pode ser desfeito por essa
    sincronização). Roda depois de qualquer import (PC ou SC) - a
    Criticidade fica em Solicitacoes mas o espelho é em Pedidos, e aqui
    sempre lê o estado atual das duas abas de novo (nunca confia em cache),
    já que o import mexeu numa delas. Devolve quantas linhas de Pedidos
    foram atualizadas."""
    ws_solicitacoes = spreadsheet.worksheet(ABA_SOLICITACOES_IMPORT)
    dados_sol = ws_solicitacoes.get_all_values()
    scs_compra_direta = set()
    cabecalho_sol = dados_sol[0] if dados_sol else []
    # Sem a aba/colunas de Criticidade a regra por Condição "PAGO" (abaixo)
    # continua valendo - só a parte por SC fica vazia.
    if "SOLICITAÇÃO" in cabecalho_sol and "CRITICIDADE" in cabecalho_sol:
        idx_sc_sol = cabecalho_sol.index("SOLICITAÇÃO")
        idx_criticidade = cabecalho_sol.index("CRITICIDADE")
        for linha in dados_sol[1:]:
            if idx_criticidade < len(linha) and linha[idx_criticidade].strip().upper() in CRITICIDADES_COMPRA_DIRETA_IMPORT:
                sc = limpar_numero_texto_import(linha[idx_sc_sol] if idx_sc_sol < len(linha) else "")
                if sc:
                    scs_compra_direta.add(sc.zfill(6))

    ws_pedidos = spreadsheet.worksheet(ABA_PEDIDOS_IMPORT)
    dados_ped = ws_pedidos.get_all_values()
    if not dados_ped:
        return 0
    cabecalho_ped = dados_ped[0]
    col_sc_ped = resolver_coluna_real_import(cabecalho_ped, "SOLICITAÇÃO", ALIASES_PEDIDOS_IMPORT)
    if not col_sc_ped or "STATUS" not in cabecalho_ped:
        return 0
    idx_sc_ped = cabecalho_ped.index(col_sc_ped)
    idx_status_ped = cabecalho_ped.index("STATUS")
    col_entrega_ped = resolver_coluna_real_import(cabecalho_ped, "ENTREGA", {})
    idx_entrega_ped = cabecalho_ped.index(col_entrega_ped) if col_entrega_ped else None
    col_condicao_ped = resolver_coluna_real_import(cabecalho_ped, "CONDIÇÃO PAGAMENTO", ALIASES_PEDIDOS_IMPORT)
    idx_condicao_ped = cabecalho_ped.index(col_condicao_ped) if col_condicao_ped else None

    celulas = []
    for i, linha in enumerate(dados_ped[1:], start=2):
        sc_pedido = limpar_numero_texto_import(linha[idx_sc_ped] if idx_sc_ped < len(linha) else "")
        # Condição de pagamento PAGO = compra direta (decisão explícita do
        # usuário, 2026-10-16): vale por linha, mesmo sem Criticidade na SC.
        condicao_paga = (
            idx_condicao_ped is not None and idx_condicao_ped < len(linha)
            and linha[idx_condicao_ped].strip().upper() == CONDICAO_PAGAMENTO_COMPRA_DIRETA_IMPORT
        )
        if condicao_paga or (sc_pedido and sc_pedido.zfill(6) in scs_compra_direta):
            if idx_entrega_ped is not None and idx_entrega_ped < len(linha) and linha[idx_entrega_ped].strip():
                continue  # ja atendido de verdade - Entrega nao pode ser desfeita
            status_atual = linha[idx_status_ped] if idx_status_ped < len(linha) else ""
            # CONTRATO (definido por usuario do Totvs, ver USUARIOS_PEDIDO_CONTRATO_IMPORT)
            # nunca e' sobrescrito por esta sincronizacao. Ja ERRO por valor
            # zerado SIM: compra direta esta acima de ERRO.
            if status_atual.strip().upper() not in (STATUS_COMPRA_DIRETA_IMPORT, STATUS_CONTRATO_PEDIDO_IMPORT):
                celulas.append(gspread.Cell(i, idx_status_ped + 1, STATUS_COMPRA_DIRETA_IMPORT))

    if celulas:
        ws_pedidos.update_cells(celulas, value_input_option="RAW")
    return len(celulas)


def forcar_atendido_quando_entrega_import(spreadsheet) -> int:
    """Varredura geral (decisão explícita do usuário, 2026-09-24/25): quando
    o Pedido tem ENTREGA preenchida (NF classificada), o status correto e'
    ATENDIDO se a Qtd Entregue já cobre a Qtd pedida, ou ENTREGA PARCIAL se
    ainda falta (ver status_por_entrega_import) - sempre prevalece sobre
    qualquer outro status que a linha tivesse (Compra Direta, Correção de
    Processo, Enviado ao Fornecedor, etc.). Roda periodicamente (ver
    agente_importador.py) como uma rede de segurança, cobrindo qualquer
    causa de divergência - não só a sincronização de Compra Direta.
    Devolve quantas linhas foram corrigidas."""
    ws_pedidos = spreadsheet.worksheet(ABA_PEDIDOS_IMPORT)
    dados_ped = ws_pedidos.get_all_values()
    if not dados_ped:
        return 0
    cabecalho_ped = dados_ped[0]
    col_entrega = resolver_coluna_real_import(cabecalho_ped, "ENTREGA", {})
    col_qtd = resolver_coluna_real_import(cabecalho_ped, "QTD", {})
    col_qtd_entregue = resolver_coluna_real_import(cabecalho_ped, "QTD ENTREGUE", ALIASES_PEDIDOS_IMPORT)
    if not col_entrega or "STATUS" not in cabecalho_ped:
        return 0
    idx_entrega = cabecalho_ped.index(col_entrega)
    idx_status = cabecalho_ped.index("STATUS")
    idx_qtd = cabecalho_ped.index(col_qtd) if col_qtd else None
    idx_qtd_entregue = cabecalho_ped.index(col_qtd_entregue) if col_qtd_entregue else None

    celulas = []
    for i, linha in enumerate(dados_ped[1:], start=2):
        if idx_entrega < len(linha) and linha[idx_entrega].strip():
            qtd_str = linha[idx_qtd] if idx_qtd is not None and idx_qtd < len(linha) else ""
            qtd_entregue_str = linha[idx_qtd_entregue] if idx_qtd_entregue is not None and idx_qtd_entregue < len(linha) else ""
            alvo = status_por_entrega_import(qtd_str, qtd_entregue_str)
            status_atual = linha[idx_status] if idx_status < len(linha) else ""
            # Desde 2026-10-05 (regra dos 3 fatores) esta varredura NUNCA marca
            # ATENDIDO: ela só enxerga a data da NF (ENTREGA), e ATENDIDO exige
            # também Num da Nota + Status Aprov "Aprovado - Totalmente
            # Entregue", que só o import tem (ver atendido_confirmado_import).
            # Continua corrigindo pra ENTREGA PARCIAL quando falta quantidade.
            # CONTRATO (por usuario do Totvs) nunca e' sobrescrito por esta varredura.
            if alvo == STATUS_ENTREGA_PARCIAL_IMPORT and status_atual.strip().upper() not in (alvo, STATUS_CONTRATO_PEDIDO_IMPORT):
                celulas.append(gspread.Cell(i, idx_status + 1, alvo))

    if celulas:
        ws_pedidos.update_cells(celulas, value_input_option="RAW")
    return len(celulas)


STATUS_ENVIADO_FORNECEDOR_IMPORT = "ENVIADO AO FORNECEDOR"


def reverter_atendido_sem_entrega_import(spreadsheet) -> list:
    """ATENDIDO sem ENTREGA (data da NF) em branco volta pra ENVIADO AO
    FORNECEDOR (decisão explícita do usuário, 2026-10-05: "o que está
    atendido, que não tem número da NF, data de dig, volta a enviado ao
    fornecedor"). ATENDIDO só é gravado automaticamente com a NF registrada,
    então ATENDIDO sem ENTREGA é sempre indevido (caso real: 178996 e mais 8
    pedidos). Devolve a lista de pedidos revertidos."""
    ws = spreadsheet.worksheet(ABA_PEDIDOS_IMPORT)
    dados = ws.get_all_values()
    if not dados:
        return []
    cab = dados[0]
    col_ent = resolver_coluna_real_import(cab, "ENTREGA", {})
    col_ped = resolver_coluna_real_import(cab, "PEDIDO", {})
    if not col_ent or not col_ped or "STATUS" not in cab:
        return []
    i_ent, i_ped, i_st = cab.index(col_ent), cab.index(col_ped), cab.index("STATUS")
    celulas, pedidos = [], set()
    for i, linha in enumerate(dados[1:], start=2):
        if len(linha) > i_st and linha[i_st].strip().upper() == STATUS_ATENDIDO_IMPORT:
            if not (len(linha) > i_ent and linha[i_ent].strip()):
                celulas.append(gspread.Cell(i, i_st + 1, STATUS_ENVIADO_FORNECEDOR_IMPORT))
                pedidos.add(linha[i_ped].strip())
    if celulas:
        ws.update_cells(celulas, value_input_option="RAW")
    return sorted(p for p in pedidos if p)


def forcar_pedido_gerado_quando_sem_status_import(spreadsheet) -> int:
    """Varredura geral (decisão explícita do usuário, 2026-09-30): Solicitação
    que já tem PEDIDO preenchido mas STATUS em branco (Pedido gerado antes de
    existir o rastreamento pela Legenda do Totvs, então o relatório de SC
    atual não traz mais essa linha - status_da_legenda_import nunca teria
    como preenchê-la) recebe PEDIDO GERADO. Só preenche quando STATUS está
    em branco - nunca sobrescreve um status já existente (incluindo os da
    própria Legenda). Roda depois de qualquer import (PC ou SC) e
    periodicamente (ver agente_importador.py) como rede de segurança.
    Devolve quantas linhas foram corrigidas."""
    ws_sol = spreadsheet.worksheet(ABA_SOLICITACOES_IMPORT)
    dados_sol = ws_sol.get_all_values()
    if not dados_sol:
        return 0
    cabecalho_sol = dados_sol[0]
    col_pedido = resolver_coluna_real_import(cabecalho_sol, "PEDIDO", {})
    if not col_pedido or "STATUS" not in cabecalho_sol:
        return 0
    idx_pedido = cabecalho_sol.index(col_pedido)
    idx_status = cabecalho_sol.index("STATUS")

    celulas = []
    for i, linha in enumerate(dados_sol[1:], start=2):
        status_atual = linha[idx_status] if idx_status < len(linha) else ""
        if status_atual.strip():
            continue
        pedido = linha[idx_pedido] if idx_pedido < len(linha) else ""
        if pedido.strip():
            celulas.append(gspread.Cell(i, idx_status + 1, STATUS_PEDIDO_GERADO_SOLICITACOES_IMPORT))

    if celulas:
        ws_sol.update_cells(celulas, value_input_option="RAW")
    return len(celulas)


STATUS_REJEITADO_SOLICITACOES_IMPORT = "REJEITADO"
STATUS_SOLICITACAO_ATENDIDA_IMPORT = {"ATENDIDA", "ATENDIDO"}


def rejeitar_solicitacoes_atendidas_sem_pedido_import(spreadsheet) -> int:
    """Varredura geral (decisão explícita do usuário, 2026-10-22): Solicitação
    ATENDIDA que não tem número de Pedido (nem na própria linha, nem na aba
    Pedidos cruzando Solicitação+Produto - ver
    carregar_mapa_pedidos_por_produto_import) vira REJEITADO. REJEITADO não
    está em GATILHO_STATUS_SOLICITACOES_IMPORT, então um import posterior não
    volta a linha para ATENDIDA. Devolve quantas linhas foram alteradas."""
    ws_sol = spreadsheet.worksheet(ABA_SOLICITACOES_IMPORT)
    dados_sol = ws_sol.get_all_values()
    if not dados_sol:
        return 0
    cabecalho_sol = dados_sol[0]
    col_pedido = resolver_coluna_real_import(cabecalho_sol, "PEDIDO", {})
    col_sc = resolver_coluna_real_import(cabecalho_sol, "SOLICITAÇÃO", {})
    col_produto = resolver_coluna_real_import(cabecalho_sol, "PRODUTO", {})
    if not col_pedido or "STATUS" not in cabecalho_sol:
        return 0
    idx_pedido = cabecalho_sol.index(col_pedido)
    idx_status = cabecalho_sol.index("STATUS")
    idx_sc = cabecalho_sol.index(col_sc) if col_sc else None
    idx_produto = cabecalho_sol.index(col_produto) if col_produto else None
    pedidos_por_produto = carregar_mapa_pedidos_por_produto_import(spreadsheet)

    celulas = []
    for i, linha in enumerate(dados_sol[1:], start=2):
        status_atual = (linha[idx_status] if idx_status < len(linha) else "").strip().upper()
        if status_atual not in STATUS_SOLICITACAO_ATENDIDA_IMPORT:
            continue
        if (linha[idx_pedido] if idx_pedido < len(linha) else "").strip():
            continue
        if idx_sc is not None and idx_produto is not None:
            chave = (
                fmt_solicitacao_import(linha[idx_sc] if idx_sc < len(linha) else ""),
                fmt_produto_import(linha[idx_produto] if idx_produto < len(linha) else ""),
            )
            if chave in pedidos_por_produto:
                continue  # Pedido existe na aba Pedidos - so a SC nao recebeu a referencia
        celulas.append(gspread.Cell(i, idx_status + 1, STATUS_REJEITADO_SOLICITACOES_IMPORT))

    if celulas:
        ws_sol.update_cells(celulas, value_input_option="RAW")
    return len(celulas)


def corrigir_marcador_pagamento_import(spreadsheet) -> int:
    """PAGAMENTO só recebe o marcador "------" (condição a prazo, sem data de
    pagamento a esperar) quando a linha é criada, e o import nunca mais
    recalcula - se a Condição Pagamento for corrigida depois (ex.: de A PRAZO
    para A VISTA, ou o Totvs mandou outra condição na 1ª importação), o
    "------" ficava preso e o SLA de pagamento ficava em branco. Esta varredura
    limpa o "------" das linhas cuja condição atual é A VISTA/PAGO/ENT+PARC/
    VENCIDO (CONDICOES_PAGAMENTO_SEM_MARCADOR_IMPORT). Devolve quantas
    células foram limpas."""
    ws = spreadsheet.worksheet(ABA_PEDIDOS_IMPORT)
    dados = ws.get_all_values()
    if not dados:
        return 0
    cabecalho = dados[0]
    col_cond = resolver_coluna_real_import(cabecalho, "CONDIÇÃO PAGAMENTO", ALIASES_PEDIDOS_IMPORT)
    col_pag = resolver_coluna_real_import(cabecalho, "PAGAMENTO", {})
    if not col_cond or not col_pag:
        return 0
    idx_cond = cabecalho.index(col_cond)
    idx_pag = cabecalho.index(col_pag)

    celulas = []
    for i, linha in enumerate(dados[1:], start=2):
        pagamento = linha[idx_pag].strip() if idx_pag < len(linha) else ""
        condicao = linha[idx_cond].strip().upper() if idx_cond < len(linha) else ""
        if pagamento == "------" and condicao in CONDICOES_PAGAMENTO_SEM_MARCADOR_IMPORT:
            celulas.append(gspread.Cell(i, idx_pag + 1, ""))

    if celulas:
        ws.update_cells(celulas, value_input_option="RAW")
    return len(celulas)


def _indices_valor_zerado_pedidos_import(cabecalho):
    col_qtd = resolver_coluna_real_import(cabecalho, "QTD", {})
    col_preco = resolver_coluna_real_import(cabecalho, "PREÇO UNITÁRIO", ALIASES_PEDIDOS_IMPORT)
    col_entrega = resolver_coluna_real_import(cabecalho, "ENTREGA", {})
    return (
        cabecalho.index(col_qtd) if col_qtd else None,
        cabecalho.index(col_preco) if col_preco else None,
        cabecalho.index(col_entrega) if col_entrega else None,
    )


def linha_pedido_com_valor_zerado_import(linha, idx_qtd, idx_preco, idx_entrega) -> bool:
    """Regra de ERRO por valor zerado aplicada a uma linha da aba Pedidos
    (ver STATUS_ERRO_VALOR_ZERADO_IMPORT). Entrega preenchida não conta."""
    if idx_entrega is not None and idx_entrega < len(linha) and linha[idx_entrega].strip():
        return False
    qtd = linha[idx_qtd] if idx_qtd is not None and idx_qtd < len(linha) else None
    preco = linha[idx_preco] if idx_preco is not None and idx_preco < len(linha) else None
    return tem_valor_zerado_import(qtd, preco)


def marcar_erro_valores_zerados_import(spreadsheet) -> int:
    """Varredura geral (decisão explícita do usuário, 2026-10-29): linha da
    aba Pedidos com QTD ou PREÇO UNITÁRIO zerados recebe STATUS = ERRO, exceto
    CONTRATO, COMPRA DIRETA e linha com ENTREGA preenchida (compra direta
    está acima de ERRO; a sincronização de compra direta roda antes e desfaz
    um ERRO que tenha ficado numa linha de compra direta). Devolve quantas linhas foram alteradas."""
    ws = spreadsheet.worksheet(ABA_PEDIDOS_IMPORT)
    dados = ws.get_all_values()
    if not dados or "STATUS" not in dados[0]:
        return 0
    cabecalho = dados[0]
    idx_status = cabecalho.index("STATUS")
    idx_qtd, idx_preco, idx_entrega = _indices_valor_zerado_pedidos_import(cabecalho)
    if idx_qtd is None and idx_preco is None:
        return 0

    celulas = []
    for i, linha in enumerate(dados[1:], start=2):
        status = (linha[idx_status] if idx_status < len(linha) else "").strip().upper()
        if status in (STATUS_ERRO_VALOR_ZERADO_IMPORT, STATUS_CONTRATO_PEDIDO_IMPORT, STATUS_COMPRA_DIRETA_IMPORT):
            continue
        if linha_pedido_com_valor_zerado_import(linha, idx_qtd, idx_preco, idx_entrega):
            celulas.append(gspread.Cell(i, idx_status + 1, STATUS_ERRO_VALOR_ZERADO_IMPORT))

    if celulas:
        ws.update_cells(celulas, value_input_option="RAW")
    return len(celulas)


def carregar_descricoes_solicitacoes_import(spreadsheet):
    """Monta um lookup (SOLICITAÇÃO, PRODUTO) -> DESCRICAO a partir da aba
    Solicitacoes, usado pra corrigir a Descricao vinda do relatorio de
    Pedidos do Totvs quando ela vem errada (ver comentario em
    processar_linhas_import). Devolve {} se a aba nao existir/estiver vazia
    ou faltar alguma das 3 colunas - nesse caso o import de Pedidos
    simplesmente nao aplica nenhuma correcao."""
    try:
        worksheet = spreadsheet.worksheet(ABA_SOLICITACOES_IMPORT)
    except gspread.WorksheetNotFound:
        return {}

    valores = worksheet.get_all_values()
    if not valores:
        return {}
    cabecalho = valores[0]
    col_sol = resolver_coluna_real_import(cabecalho, "SOLICITAÇÃO", {"SOLICITAÇÃO": ["SOLICITAÇÃO", "SOLICITACAO"]})
    col_produto = resolver_coluna_real_import(cabecalho, "PRODUTO", {})
    col_desc = resolver_coluna_real_import(cabecalho, "DESCRICAO", {})
    if not col_sol or not col_produto or not col_desc:
        return {}
    idx_sol = cabecalho.index(col_sol)
    idx_produto = cabecalho.index(col_produto)
    idx_desc = cabecalho.index(col_desc)

    lookup = {}
    for linha in valores[1:]:
        if len(linha) <= max(idx_sol, idx_produto, idx_desc):
            continue
        sol = fmt_solicitacao_import(linha[idx_sol])
        produto = fmt_produto_import(linha[idx_produto])
        descricao = fmt_texto_import(linha[idx_desc])
        if sol and produto and descricao:
            lookup[(sol, produto)] = descricao
    return lookup


def carregar_mapa_pedidos_por_produto_import(spreadsheet):
    """Monta um lookup (SOLICITAÇÃO, PRODUTO) -> PEDIDO a partir da aba
    Pedidos, usado como fallback no import de Solicitacoes quando o proprio
    relatorio do Totvs nao traz o Num. Pedido preenchido (acontece mesmo com
    o Pedido ja gerado e ATENDIDO - visto ao vivo nas SCs 140965/140963, ver
    comentario em processar_linhas_import). Devolve {} se a aba nao
    existir/estiver vazia ou faltar alguma das 3 colunas - nesse caso o
    import de Solicitacoes simplesmente nao aplica nenhum fallback."""
    try:
        worksheet = spreadsheet.worksheet(ABA_PEDIDOS_IMPORT)
    except gspread.WorksheetNotFound:
        return {}

    valores = worksheet.get_all_values()
    if not valores:
        return {}
    cabecalho = valores[0]
    col_sol = resolver_coluna_real_import(cabecalho, "SOLICITAÇÃO", ALIASES_PEDIDOS_IMPORT)
    col_produto = resolver_coluna_real_import(cabecalho, "PRODUTO", {})
    col_pedido = resolver_coluna_real_import(cabecalho, "PEDIDO", {})
    if not col_sol or not col_produto or not col_pedido:
        return {}
    idx_sol = cabecalho.index(col_sol)
    idx_produto = cabecalho.index(col_produto)
    idx_pedido = cabecalho.index(col_pedido)
    idx_status = cabecalho.index("STATUS") if "STATUS" in cabecalho else None
    excluido = normalizar_status_import(STATUS_EXCLUIDO_TOTVS_IMPORT)

    lookup = {}
    for linha in valores[1:]:
        if len(linha) <= max(idx_sol, idx_produto, idx_pedido):
            continue
        # Pedido excluido no Totvs nao conta como pedido da SC (2026-12-01).
        if idx_status is not None and idx_status < len(linha) and normalizar_status_import(linha[idx_status]) == excluido:
            continue
        sol = fmt_solicitacao_import(linha[idx_sol])
        produto = fmt_produto_import(linha[idx_produto])
        pedido = fmt_inteiro_import(linha[idx_pedido])
        if sol and produto and pedido:
            lookup.setdefault((sol, produto), pedido)
    return lookup


def obter_ou_criar_aba_import(spreadsheet, nome_aba, cabecalho_padrao=None):
    try:
        return spreadsheet.worksheet(nome_aba)
    except gspread.WorksheetNotFound:
        aba = spreadsheet.add_worksheet(title=nome_aba, rows=1000, cols=max(20, len(cabecalho_padrao or [])))
        if cabecalho_padrao:
            aba.update([cabecalho_padrao], "A1")
        return aba


_RE_CONDICAO_PAGAMENTO_IMPORT = re.compile(
    r"^(A VISTA|À VISTA|A PRAZO|PAGO|VENCIDO|ANTECIPADO|CART[AÃ]O\b.*|BOLETO\b.*|ENTR?\s*\+.*|[AÁÀ] PRAZO\b.*"
    r"|\d+\s*PARCELAS?\b.*|\d+([\s,/%+]+\d+)*\s*(%|DIAS?|DDL?|DD|D)?(\s*D)?)$"
)


def _parece_condicao_pagamento_import(serie) -> float:
    """Fracao dos valores preenchidos que tem cara de condicao de pagamento
    ("A VISTA", "30 DIAS D", "30/60 DD", "ENT+15", "PAGO"...)."""
    valores = [str(v).strip().upper() for v in serie if str(v).strip() and str(v).strip().lower() != "nan"]
    if not valores:
        return 0.0
    return sum(1 for v in valores if len(v) <= 30 and _RE_CONDICAO_PAGAMENTO_IMPORT.match(v)) / len(valores)


def liberacao_so_aprovado_import(df):
    """Dt Lib. PC so vale com o pedido 100% aprovado - so as 3 condicoes:
    "Aprovado - Aguardando Entrega", "Entregue Parcial" e "Totalmente
    Entregue". O
    Totvs tambem preenche essa data em pedido "Pendente (Nivel 02/03)" -
    aprovacao de um nivel so -, que nao pode virar Aprovação PC no painel
    (decisao do usuario, 2026-11-13)."""
    if "Dt Lib. PC" not in df.columns or "Status Aprov" not in df.columns:
        return df
    # "Entregue Parcial" e "Totalmente Entregue" podem vir com ou sem o
    # prefixo "Aprovado - " (o MATA121 de 04/11 traz com prefixo).
    status = df["Status Aprov"].fillna("").astype(str).str.upper().str.split().str.join(" ")
    aprovado = status.isin([
        "APROVADO - AGUARDANDO ENTREGA",
        "ENTREGUE PARCIAL", "APROVADO - ENTREGUE PARCIAL",
        "TOTALMENTE ENTREGUE", "APROVADO - TOTALMENTE ENTREGUE",
    ])
    df = df.copy()
    df["Dt Lib. PC"] = df["Dt Lib. PC"].astype(object)
    df.loc[~aprovado, "Dt Lib. PC"] = ""
    return df


# Pedidos emitidos por esses usuarios do Totvs ("Nome Usuario" do MATA121) NAO
# existem pro portal: sao descartados do arquivo antes de qualquer gravacao
# (decisao explicita do usuario, 2026-12-04: "esse nao e para existir, pedido
# com esse usuario deve ser excluido da base"). Sem isso o proximo arquivo do
# Totvs traria de volta o que foi apagado da aba Pedidos.
USUARIOS_PEDIDO_IGNORADOS_import = {"BIANCAGEISSLER"}


def remover_usuarios_ignorados_import(df):
    """Tira do DataFrame do MATA121 as linhas dos usuarios ignorados."""
    if "Nome Usuario" not in df.columns:
        return df
    usuario = df["Nome Usuario"].map(
        lambda v: "".join(c for c in normalizar_status_import(v if isinstance(v, str) else "") if c.isalnum())
    )
    return df[~usuario.isin(USUARIOS_PEDIDO_IGNORADOS_import)]


def normalizar_colunas_descricao_pc_import(df):
    """O relatorio de Pedidos do Totvs traz DUAS colunas com o MESMO nome
    "Descricao" (o pandas renomeia a 2a pra "Descricao.1"): uma e a descricao
    do item, a outra a Condicao de Pagamento - e a ORDEM entre elas muda
    (ate 22/10/2026 a condicao vinha primeiro; a partir do export de
    23/10/2026 veio depois, e o painel passou a mostrar descricao no lugar do
    prazo). Como o nome nao distingue as duas, decide PELO CONTEUDO: a coluna
    com cara de condicao de pagamento vira "Descricao" (origem de CONDIÇÃO
    PAGAMENTO no MAPA) e a outra vira "Descricao.1" (origem de DESCRICAO).
    Com uma "Descricao" so (coluna de condicao fora do browse), ela e a do
    item e a condicao fica em branco."""
    candidatas = [c for c in df.columns if str(c) == "Descricao" or str(c).startswith("Descricao.")]
    if not candidatas:
        return df
    if len(candidatas) == 1:
        return df.rename(columns={candidatas[0]: "Descricao.1"}).assign(Descricao="")
    notas = {c: _parece_condicao_pagamento_import(df[c]) for c in candidatas}
    col_condicao = max(candidatas, key=lambda c: notas[c])
    col_item = next(c for c in candidatas if c != col_condicao)
    df = df.rename(columns={col_condicao: "__condicao__", col_item: "__item__"})
    return df.rename(columns={"__condicao__": "Descricao", "__item__": "Descricao.1"})


def processar_arquivo_pc_import(arquivo, spreadsheet):
    worksheet = obter_ou_criar_aba_import(spreadsheet, ABA_PEDIDOS_IMPORT)
    indice_existentes, cabecalho_real = carregar_indice_existentes_import(worksheet, CHAVE_PEDIDOS_IMPORT, ALIASES_PEDIDOS_IMPORT)
    if not cabecalho_real:
        raise RuntimeError(f"Aba '{ABA_PEDIDOS_IMPORT}' está vazia (sem cabeçalho). Configure o cabeçalho antes de importar.")

    correcao_descricao = carregar_descricoes_solicitacoes_import(spreadsheet)

    arquivo.seek(0)
    df = pd.read_excel(arquivo, sheet_name=aba_de_dados_totvs_import(arquivo), header=1)
    df = normalizar_colunas_descricao_pc_import(df)
    df = liberacao_so_aprovado_import(df)
    df = remover_usuarios_ignorados_import(df)
    novas_linhas, atualizacoes, duplicadas, atualizadas, chaves_deste_arquivo = processar_linhas_import(
        df, MAPA_PEDIDOS_IMPORT, cabecalho_real, ALIASES_PEDIDOS_IMPORT, CAMPOS_MANUAIS_PEDIDOS_IMPORT,
        CHAVE_PEDIDOS_IMPORT, indice_existentes,
        campo_status="STATUS", calcular_status=valor_status_origem_import, gatilho_status=STATUS_GATILHO_SUBSTITUICAO_IMPORT,
        campos_obrigatorios=CAMPOS_OBRIGATORIOS_PEDIDOS_IMPORT,
        campos_sempre_sobrescreve=CAMPOS_SEMPRE_SOBRESCREVE_PEDIDOS_IMPORT,
        correcao_descricao=correcao_descricao,
        confirma_atendido=atendido_confirmado_import,
        status_forcado=status_forcado_por_usuario_import,
    )
    atualizacoes_exclusao = detectar_pedidos_excluidos_import(indice_existentes, chaves_deste_arquivo, cabecalho_real)
    aplicar_no_google_sheets_import(worksheet, novas_linhas, atualizacoes + atualizacoes_exclusao)
    return len(novas_linhas), duplicadas, atualizadas, len(atualizacoes_exclusao)


def processar_arquivo_sc_import(arquivo, spreadsheet):
    worksheet = obter_ou_criar_aba_import(spreadsheet, ABA_SOLICITACOES_IMPORT, CABECALHO_SOLICITACOES_IMPORT)
    indice_existentes, cabecalho_real = carregar_indice_existentes_import(worksheet, CHAVE_SOLICITACOES_IMPORT, {})
    if not cabecalho_real:
        cabecalho_real = CABECALHO_SOLICITACOES_IMPORT

    mapa_pedidos_por_produto = carregar_mapa_pedidos_por_produto_import(spreadsheet)

    arquivo.seek(0)
    df = pd.read_excel(arquivo, sheet_name=aba_de_dados_totvs_import(arquivo), header=1)
    novas_linhas, atualizacoes, duplicadas, atualizadas, _ = processar_linhas_import(
        df, MAPA_SOLICITACOES_IMPORT, cabecalho_real, {}, CAMPOS_MANUAIS_SOLICITACOES_IMPORT,
        CHAVE_SOLICITACOES_IMPORT, indice_existentes,
        campo_status="STATUS", calcular_status=status_da_legenda_import,
        gatilho_status=GATILHO_STATUS_SOLICITACOES_IMPORT,
        campos_sempre_sobrescreve=CAMPOS_SEMPRE_SOBRESCREVE_SOLICITACOES_IMPORT,
        mapa_pedidos_por_produto=mapa_pedidos_por_produto,
        campos_espelho=CAMPOS_ESPELHO_SOLICITACOES_IMPORT,
    )
    aplicar_no_google_sheets_import(worksheet, novas_linhas, atualizacoes)
    return len(novas_linhas), duplicadas, atualizadas


def processar_upload_protheus(arquivo):
    """Recebe um arquivo enviado via st.file_uploader, descobre se e PC ou SC
    e aplica a mesma logica do agente local direto no Google Sheets. Devolve
    (ok: bool, mensagem: str)."""
    try:
        client, _ = obter_client_gspread()
        spreadsheet = client.open_by_key(FILE_ID)
    except Exception as e:
        return False, f"❌ Erro ao conectar no Google Sheets: {e}"

    try:
        tipo = detectar_tipo_arquivo_import(arquivo)
        if tipo == "PC":
            novos, dup, atualizadas, excluidos = processar_arquivo_pc_import(arquivo, spreadsheet)
            msg_excluidos = f", {excluidos} marcado(s) como '{STATUS_EXCLUIDO_TOTVS_IMPORT}' (sumiram do relatório)" if excluidos else ""
            msg_compra_direta = _sufixo_compra_direta_import(spreadsheet)
            return True, f"✅ Pedidos: {novos} linha(s) nova(s), {atualizadas} atualizada(s) (campos em branco/status){msg_excluidos}, {dup} sem nenhuma alteração.{msg_compra_direta}"
        elif tipo == "SC":
            novos, dup, atualizadas = processar_arquivo_sc_import(arquivo, spreadsheet)
            msg_compra_direta = _sufixo_compra_direta_import(spreadsheet)
            return True, f"✅ Solicitações: {novos} linha(s) nova(s), {atualizadas} atualizada(s), {dup} sem nenhuma alteração.{msg_compra_direta}"
        else:
            return False, "❌ Layout do arquivo não reconhecido (não parece Listagem de Pedidos nem de Solicitações do Protheus)."
    except Exception as e:
        return False, f"❌ Erro ao processar o arquivo: {e}"


def _sufixo_compra_direta_import(spreadsheet) -> str:
    """Roda sincronizar_status_compra_direta_import e depois
    forcar_atendido_quando_entrega_import (nessa ordem - a segunda corrige
    qualquer coisa que a primeira, ou qualquer outra causa, tenha deixado
    errada) e devolve um sufixo de mensagem pronto pra concatenar no
    retorno de processar_upload_protheus - nunca deixa uma falha nessa
    sincronização derrubar o import principal (que já rodou e já foi salvo
    com sucesso antes desta parte)."""
    partes = []
    try:
        atualizados = sincronizar_status_compra_direta_import(spreadsheet)
        if atualizados:
            partes.append(f" {atualizados} pedido(s) marcado(s) como 'COMPRA DIRETA' (Criticidade da Solicitação).")
    except Exception as e:
        partes.append(f" ⚠️ Falha ao sincronizar status de Compra Direta: {e}")
    try:
        corrigidos = forcar_atendido_quando_entrega_import(spreadsheet)
        if corrigidos:
            partes.append(f" {corrigidos} pedido(s) corrigido(s) para 'ATENDIDO' (já tinham Entrega registrada).")
    except Exception as e:
        partes.append(f" ⚠️ Falha ao forçar status Atendido: {e}")
    try:
        revertidos = reverter_atendido_sem_entrega_import(spreadsheet)
        if revertidos:
            partes.append(f" {len(revertidos)} pedido(s) ATENDIDO sem NF voltaram para 'ENVIADO AO FORNECEDOR': {', '.join(revertidos)}.")
    except Exception as e:
        partes.append(f" ⚠️ Falha ao reverter ATENDIDO sem NF: {e}")
    try:
        corrigidos_sol = forcar_pedido_gerado_quando_sem_status_import(spreadsheet)
        if corrigidos_sol:
            partes.append(f" {corrigidos_sol} solicitação(ões) marcada(s) como 'PEDIDO GERADO' (já tinham Pedido mas nenhum status).")
    except Exception as e:
        partes.append(f" ⚠️ Falha ao forçar status Pedido Gerado em Solicitações: {e}")
    try:
        rejeitadas_sol = rejeitar_solicitacoes_atendidas_sem_pedido_import(spreadsheet)
        if rejeitadas_sol:
            partes.append(f" {rejeitadas_sol} solicitação(ões) ATENDIDA(S) sem Pedido marcada(s) como 'REJEITADO'.")
    except Exception as e:
        partes.append(f" ⚠️ Falha ao rejeitar Solicitações atendidas sem Pedido: {e}")
    try:
        com_erro = marcar_erro_valores_zerados_import(spreadsheet)
        if com_erro:
            partes.append(f" {com_erro} pedido(s) com preço ou quantidade zerados marcado(s) como 'ERRO'.")
    except Exception as e:
        partes.append(f" ⚠️ Falha ao marcar ERRO por valor zerado: {e}")
    try:
        limpos = corrigir_marcador_pagamento_import(spreadsheet)
        if limpos:
            partes.append(f" {limpos} pedido(s) com Condição A VISTA/PAGO tiveram o marcador '------' de Pagamento removido.")
    except Exception as e:
        partes.append(f" ⚠️ Falha ao corrigir marcador de Pagamento: {e}")
    return "".join(partes)

