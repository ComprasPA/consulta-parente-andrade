import io
"""Testes da logica pura de importacao (Protheus -> Google Sheets).

Cobre normalizacao/formatacao de valores, deteccao de tipo de arquivo (PC/SC),
o motor de dedup/atualizacao (`processar_linhas_import`) e a deteccao de
pedidos excluidos no Totvs. Nao cobre I/O real com Google Sheets (gspread) -
essas funcoes recebem um worksheet/spreadsheet fake (stub simples) em vez de
uma conexao de verdade.
"""

from io import BytesIO

import pandas as pd
import pytest

import importador_protheus as ip


# ---------------------------------------------------------------------------
# Normalizadores e limpadores basicos
# ---------------------------------------------------------------------------

class TestNormalizarNome:
    def test_upper_strip(self):
        assert ip.normalizar_nome_import("  produto  ") == "PRODUTO"

    def test_remove_i_e_a_acentuados(self):
        # A funcao so troca Í->I e Ã->A - Ç fica como esta (nao e um bug
        # coberto por esse teste, so o comportamento real e documentado).
        assert ip.normalizar_nome_import("SOLICITAÇÃO") == "SOLICITAÇAO"


class TestNormalizarStatus:
    def test_remove_todos_acentos_via_nfkd(self):
        assert ip.normalizar_status_import("Aprovação") == "APROVACAO"

    def test_vazio_ou_none(self):
        assert ip.normalizar_status_import(None) == ""
        assert ip.normalizar_status_import("") == ""

    def test_strip_e_upper(self):
        assert ip.normalizar_status_import("  pendente  ") == "PENDENTE"


class TestLimparNumeroTexto:
    @pytest.mark.parametrize("valor", ["nan", "None", "NaT", "", "  "])
    def test_valores_vazios_viram_string_vazia(self, valor):
        assert ip.limpar_numero_texto_import(valor) == ""

    def test_remove_sufixo_ponto_zero(self):
        assert ip.limpar_numero_texto_import("179785.0") == "179785"

    def test_mantem_valor_sem_sufixo(self):
        assert ip.limpar_numero_texto_import("179785") == "179785"


class TestValorEZeroOuVazio:
    @pytest.mark.parametrize("valor", ["", "0", "000", None])
    def test_considerado_vazio(self, valor):
        assert ip.valor_e_zero_ou_vazio_import(valor) is True

    @pytest.mark.parametrize("valor", ["007", "10", "abc"])
    def test_nao_considerado_vazio(self, valor):
        assert ip.valor_e_zero_ou_vazio_import(valor) is False


# ---------------------------------------------------------------------------
# Formatadores (FORMATADORES_IMPORT)
# ---------------------------------------------------------------------------

class TestFormatadores:
    def test_fmt_inteiro(self):
        assert ip.fmt_inteiro_import(10.0) == "10"
        assert ip.fmt_inteiro_import("") == ""
        assert ip.fmt_inteiro_import(float("nan")) == ""

    def test_fmt_texto(self):
        assert ip.fmt_texto_import("  Fornecedor X  ") == "Fornecedor X"
        assert ip.fmt_texto_import(float("nan")) == ""

    def test_fmt_produto_zfill_10(self):
        assert ip.fmt_produto_import("123") == "0000000123"
        assert ip.fmt_produto_import("") == ""

    def test_fmt_solicitacao_zfill_6(self):
        assert ip.fmt_solicitacao_import("3419") == "003419"
        assert ip.fmt_solicitacao_import(3419) == "003419"

    def test_fmt_centro_custo_sem_zfill(self):
        # So limpa o ".0" - nao derruba zero a esquerda de verdade.
        assert ip.fmt_centro_custo_import("1223.0") == "1223"
        assert ip.fmt_centro_custo_import("0045") == "0045"

    def test_fmt_numero_inteiro_vs_decimal(self):
        assert ip.fmt_numero_import(5.0) == "5"
        assert ip.fmt_numero_import(5.5) == "5.5"

    def test_fmt_decimal_duas_casas(self):
        assert ip.fmt_decimal_import("10") == "10.00"
        assert ip.fmt_decimal_import(10.5) == "10.50"

    def test_fmt_data_formata_dd_mm_aaaa(self):
        # Entrada real e sempre um valor de data ja tipado (pd.Timestamp),
        # como o pandas devolve ao ler uma celula de data do Excel via
        # pd.read_excel - nao uma string ISO (ver nota de bug em
        # test_ambiguidade_dayfirst_em_string_iso abaixo).
        assert ip.fmt_data_import(pd.Timestamp("2026-09-05")) == "05/09/2026"
        assert ip.fmt_data_import("") == ""

    def test_ambiguidade_dayfirst_em_string_iso(self):
        """Bug latente conhecido (nao corrigido aqui - fora do escopo desta
        tarefa de testes): fmt_data_import usa pd.to_datetime(..., dayfirst=
        True), que forca leitura dia-primeiro mesmo numa string ISO
        (AAAA-MM-DD) ja inequivoca, trocando dia/mes quando ambos sao <=12.
        Esse teste documenta o comportamento ATUAL (nao o desejado) - se
        virar um problema real (fonte de dados passar a entregar string ISO
        em vez de Timestamp/serial do Excel), a correcao é usar
        dayfirst=False quando o formato já é claramente ISO."""
        assert ip.fmt_data_import("2026-09-05") == "09/05/2026"

    def test_fmt_pagamento_calc(self):
        assert ip.fmt_pagamento_calc_import("A VISTA") == ""
        assert ip.fmt_pagamento_calc_import("PAGO") == ""
        assert ip.fmt_pagamento_calc_import("ENT +2PARC") == "------"
        assert ip.fmt_pagamento_calc_import("") == ""


class TestValorStatusOrigem:
    @pytest.mark.parametrize("texto_totvs, esperado", [
        ("Aprovado - Totalmente Entregue", "ATENDIDO"),
        ("Aprovado - Aguardando Entrega", "APROVADO"),
        ("Aprovado - Entregue Parcial", "ENTREGA PARCIAL"),
        ("Bloqueado", "BLOQUEADO"),
        ("Estornado", "ESTORNADO"),
        ("Rejeitado", "REJEITADO"),
        ("Pendente (Nível 01)", "PENDENTE DE APROVAÇÃO"),
        ("Pendente (Nível 02)", "PENDENTE DE APROVAÇÃO"),
        ("Pendente (Nível 03)", "PENDENTE DE APROVAÇÃO"),
        ("Pendente (Nível 1)", "PENDENTE DE APROVAÇÃO"),
        ("Pendente (Nível 3)", "PENDENTE DE APROVAÇÃO"),
        ("Liberado Direto", "ERRO"),
    ])
    def test_tabela_nova_do_mata121(self, texto_totvs, esperado):
        # Tabela "PLANILHA DE ATUALIZAÇÃO = NOVO STATUS NO PORTAL SGC"
        # (decisão do usuário, 2026-10-02) - com Dt Lib. PC preenchida pra não
        # cair na barreira de "Aprovado sem data".
        linha = {"Status Aprov": texto_totvs, "Dt Lib. PC": pd.Timestamp("2026-09-05"),
                 "Dt. Dig.Nota": pd.Timestamp("2026-09-20"), "Num da Nota": "000123 - 1"}
        assert ip.valor_status_origem_import(linha) == esperado

    def test_totalmente_entregue_sem_nf_nao_e_atendido(self):
        # Regra dos 3 fatores (2026-10-05): sem Dt. Dig.Nota ou sem Num da Nota
        # o pedido NAO esta atendido - vira ERRO (decisão do usuário 2026-11-13).
        base = {"Status Aprov": "Aprovado - Totalmente Entregue", "Dt Lib. PC": pd.Timestamp("2026-09-05")}
        assert ip.valor_status_origem_import({**base, "Dt. Dig.Nota": pd.Timestamp("2026-09-20")}) == "ERRO"
        assert ip.valor_status_origem_import({**base, "Num da Nota": "000123 - 1"}) == "ERRO"
        assert ip.valor_status_origem_import(base) == "ERRO"

    def test_atendido_confirmado_e_so_nf_mais_data_de_digitacao(self):
        """Decisão do usuário (2026-10-28): a NF prevalece sobre o Status Aprov."""
        ok = {"Status Aprov": "Aprovado - Totalmente Entregue", "Dt. Dig.Nota": pd.Timestamp("2026-09-20"), "Num da Nota": "000123 - 1"}
        assert ip.atendido_confirmado_import(ok) is True
        assert ip.atendido_confirmado_import({**ok, "Status Aprov": "Aprovado - Entregue Parcial"}) is True
        assert ip.atendido_confirmado_import({**ok, "Num da Nota": ""}) is False
        assert ip.atendido_confirmado_import({**ok, "Dt. Dig.Nota": None}) is False

    def test_valor_desconhecido_passa_cru_em_caixa_alta(self):
        assert ip.valor_status_origem_import({"Status Aprov": "Algo Novo"}) == "ALGO NOVO"

    def test_pendente_vira_texto_completo(self):
        linha = {"Status Aprov": "Pendente"}
        assert ip.valor_status_origem_import(linha) == "PENDENTE DE APROVAÇÃO".upper()

    def test_sem_controle_aprovacao_vira_erro(self):
        linha = {"Status Aprov": "Não possui controle de Aprovação", "Dt Lib. PC": pd.Timestamp("2026-09-05")}
        assert ip.valor_status_origem_import(linha) == "ERRO"

    def test_em_aprovacao_vira_texto_completo_pendente(self):
        # "Em aprovação" e "Pendente" são grafias diferentes do Totvs pro
        # mesmo estado - as duas têm que virar o MESMO texto canônico
        # (decisão do usuário 2026-09-28: nunca ter "EM APROVAÇÃO" e
        # "PENDENTE DE APROVAÇÃO" coexistindo como status distintos na base).
        linha = {"Status Aprov": "Em aprovação"}
        assert ip.valor_status_origem_import(linha) == "PENDENTE DE APROVAÇÃO".upper()

    def test_aprovado_vira_texto_completo_quando_tem_data_liberacao(self):
        linha = {"Status Aprov": "Aprovado", "Dt Lib. PC": pd.Timestamp("2026-09-05")}
        assert ip.valor_status_origem_import(linha) == "APROVADO"

    def test_aprovado_sem_data_liberacao_vira_pendente(self):
        """Caso real (30/09/2026): varios pedidos (180774/180825/180826/
        180831/180832/180833/180841/180857 e outros) confirmados pelo
        usuario como "ainda não foram aprovados" mesmo o Totvs mandando
        "Status Aprov" = Aprovado - sem "Dt Lib. PC" preenchida, a aprovação
        não foi de fato confirmada/finalizada no sistema deles. Decisão
        explícita do usuário: pedido sem data de aprovação nunca pode virar
        "Aprovado" na nossa base, mesmo que o texto diga isso."""
        linha = {"Status Aprov": "Aprovado", "Dt Lib. PC": ""}
        assert ip.valor_status_origem_import(linha) == "PENDENTE DE APROVAÇÃO".upper()

    def test_aprovado_sem_chave_dt_lib_pc_tambem_vira_pendente(self):
        linha = {"Status Aprov": "Aprovado"}
        assert ip.valor_status_origem_import(linha) == "PENDENTE DE APROVAÇÃO".upper()


class TestStatusDaLegenda:
    # Decisão explícita do usuário, 2026-09-29: coluna "Legenda" do
    # relatório de Solicitações do Totvs -> STATUS canônico da aba
    # Solicitacoes. Grafias exatas pedidas pelo usuário (ex.: "REJEITADA",
    # não "REJEITADO" - esse é outro status, de outro pipeline).
    @pytest.mark.parametrize("legenda,esperado", [
        ("Solicitacao bloqueada", "BLOQUEADA"),
        ("Solicitação em processo de cotação", "EM COTAÇÃO"),
        ("Solicitacao parcialmente atendida", "PARCIALMENTE ATENDIDO"),
        ("Solicitacao Pendente", "AGUARDANDO COTAÇÃO"),
        ("Solicitacao rejeitada", "REJEITADO"),
        ("Solicitacao totalmente atendida", "ATENDIDO"),
    ])
    def test_mapeia_cada_legenda_conhecida(self, legenda, esperado):
        assert ip.status_da_legenda_import({"Legenda": legenda}) == esperado

    def test_legenda_vazia_nao_mexe(self):
        assert ip.status_da_legenda_import({"Legenda": ""}) == ""

    def test_legenda_desconhecida_nao_mexe(self):
        assert ip.status_da_legenda_import({"Legenda": "Uma legenda nova que o Totvs inventou"}) == ""

    def test_gatilho_protege_status_manuais_de_outro_pipeline(self):
        # REJEITADO/CONTRATO/REVISAR são lançados a mão por
        # atualizar_pendencias_abertas.py / Portal do Comprador - um import
        # comum de Solicitações nunca pode sobrescrever esses.
        for manual in ("REJEITADO", "CONTRATO", "REVISAR"):
            assert ip.normalizar_status_import(manual) not in ip.GATILHO_STATUS_SOLICITACOES_IMPORT

    def test_gatilho_inclui_valores_automaticos_e_branco(self):
        # CONTRATO e REJEITADO sao gerados pela Legenda mas tambem lancados a
        # mao - ficam fora do gatilho (protegidos).
        assert ip.normalizar_status_import("") in ip.GATILHO_STATUS_SOLICITACOES_IMPORT
        for valor in ip.MAPA_LEGENDA_STATUS_IMPORT.values():
            if valor in ("CONTRATO", "REJEITADO"):
                continue
            assert ip.normalizar_status_import(valor) in ip.GATILHO_STATUS_SOLICITACOES_IMPORT


CABECALHO_DESTINO_SC = ["SOLICITAÇÃO", "ITEM SC", "PRODUTO", "STATUS", "LEGENDA"]


class TestImportSolicitacoesAtualizaStatusPelaLegenda:
    """Integração ponta a ponta: processar_linhas_import com os parâmetros
    reais usados por processar_arquivo_sc_import (MAPA_SOLICITACOES_IMPORT,
    CAMPOS_MANUAIS_SOLICITACOES_IMPORT, status_da_legenda_import,
    GATILHO_STATUS_SOLICITACOES_IMPORT) - garante que o import comum de
    Solicitações já grava o STATUS certo sozinho, sem precisar de ajuste
    manual depois (pedido do usuário, 2026-09-29)."""

    def _indice_existente(self, row_num=5, **valores_atuais):
        chave = (valores_atuais.get("SOLICITAÇÃO", ""), valores_atuais.get("ITEM SC", ""))
        base = {c: "" for c in CABECALHO_DESTINO_SC}
        base.update(valores_atuais)
        return {chave: {"row_num": row_num, "valores": base}}

    def _rodar(self, df, indice):
        return ip.processar_linhas_import(
            df, ip.MAPA_SOLICITACOES_IMPORT, CABECALHO_DESTINO_SC, {},
            ip.CAMPOS_MANUAIS_SOLICITACOES_IMPORT, ip.CHAVE_SOLICITACOES_IMPORT,
            indice_existentes=indice,
            campo_status="STATUS", calcular_status=ip.status_da_legenda_import,
            gatilho_status=ip.GATILHO_STATUS_SOLICITACOES_IMPORT,
            campos_sempre_sobrescreve=ip.CAMPOS_SEMPRE_SOBRESCREVE_SOLICITACOES_IMPORT,
        )

    def test_solicitacao_nova_ja_nasce_com_status_da_legenda(self):
        df = _df_origem([{
            "Numero da SC": 141500, "Item da SC": 1, "Produto": "5",
            "Legenda": "Solicitacao totalmente atendida",
        }])
        novas, atualizacoes, dup, atualizadas, chaves = self._rodar(df, indice={})
        assert len(novas) == 1
        col_status = CABECALHO_DESTINO_SC.index("STATUS")
        assert novas[0][col_status] == "ATENDIDO"

    def test_solicitacao_existente_pendente_atualiza_para_atendida(self):
        indice = self._indice_existente(SOLICITAÇÃO="141500", **{"ITEM SC": "1"}, STATUS="PENDENTE")
        df = _df_origem([{
            "Numero da SC": 141500, "Item da SC": 1, "Produto": "5",
            "Legenda": "Solicitacao totalmente atendida",
        }])
        novas, atualizacoes, dup, atualizadas, chaves = self._rodar(df, indice)
        col_status = CABECALHO_DESTINO_SC.index("STATUS") + 1
        assert (5, col_status, "ATENDIDO") in atualizacoes

    def test_status_manual_rejeitado_nao_e_sobrescrito(self):
        # REJEITADO foi lançado a mão por outro pipeline (não é o "REJEITADA"
        # que essa importação gera) - tem que ficar intocado, mesmo que
        # outros campos em branco (ex.: PRODUTO) sejam preenchidos.
        indice = self._indice_existente(SOLICITAÇÃO="141500", **{"ITEM SC": "1"}, STATUS="REJEITADO")
        df = _df_origem([{
            "Numero da SC": 141500, "Item da SC": 1, "Produto": "5",
            "Legenda": "Solicitacao totalmente atendida",
        }])
        novas, atualizacoes, dup, atualizadas, chaves = self._rodar(df, indice)
        col_status = CABECALHO_DESTINO_SC.index("STATUS") + 1
        assert not any(col == col_status for _, col, _ in atualizacoes)

    def test_status_manual_contrato_nao_e_sobrescrito(self):
        indice = self._indice_existente(SOLICITAÇÃO="141500", **{"ITEM SC": "1"}, STATUS="CONTRATO")
        df = _df_origem([{
            "Numero da SC": 141500, "Item da SC": 1, "Produto": "5",
            "Legenda": "Solicitacao Pendente",
        }])
        novas, atualizacoes, dup, atualizadas, chaves = self._rodar(df, indice)
        col_status = CABECALHO_DESTINO_SC.index("STATUS") + 1
        assert not any(col == col_status for _, col, _ in atualizacoes)

    def test_status_desconhecido_mantem_bruto_em_maiusculo(self):
        linha = {"Status Aprov": "Liberado"}
        assert ip.valor_status_origem_import(linha) == "LIBERADO"

    def test_legenda_nova_solicitacao_ja_grava_o_texto_bruto(self):
        df = _df_origem([{
            "Numero da SC": 141500, "Item da SC": 1, "Produto": "5",
            "Legenda": "Solicitacao totalmente atendida",
        }])
        novas, atualizacoes, dup, atualizadas, chaves = self._rodar(df, indice={})
        col_legenda = CABECALHO_DESTINO_SC.index("LEGENDA")
        assert novas[0][col_legenda] == "Solicitacao totalmente atendida"

    def test_legenda_sempre_sobrescreve_mesmo_ja_tendo_valor(self):
        # Ao contrario do STATUS (derivado, protegido), LEGENDA e' so um
        # espelho do Totvs - decisao explicita do usuario, 2026-09-30:
        # atualiza sempre com a ultima versao do arquivo, sem excecao.
        indice = self._indice_existente(
            SOLICITAÇÃO="141500", **{"ITEM SC": "1"},
            STATUS="ATENDIDA", LEGENDA="Solicitacao totalmente atendida",
        )
        df = _df_origem([{
            "Numero da SC": 141500, "Item da SC": 1, "Produto": "5",
            "Legenda": "Solicitacao em processo de cotacao",
        }])
        novas, atualizacoes, dup, atualizadas, chaves = self._rodar(df, indice)
        col_legenda = CABECALHO_DESTINO_SC.index("LEGENDA") + 1
        assert (5, col_legenda, "Solicitacao em processo de cotacao") in atualizacoes

    def test_legenda_nao_muda_quando_arquivo_traz_o_mesmo_texto(self):
        indice = self._indice_existente(
            SOLICITAÇÃO="141500", **{"ITEM SC": "1"},
            STATUS="ATENDIDA", LEGENDA="Solicitacao totalmente atendida",
        )
        df = _df_origem([{
            "Numero da SC": 141500, "Item da SC": 1, "Produto": "5",
            "Legenda": "Solicitacao totalmente atendida",
        }])
        novas, atualizacoes, dup, atualizadas, chaves = self._rodar(df, indice)
        col_legenda = CABECALHO_DESTINO_SC.index("LEGENDA") + 1
        assert not any(col == col_legenda for _, col, _ in atualizacoes)


# ---------------------------------------------------------------------------
# Resolucao de coluna / lookup
# ---------------------------------------------------------------------------

class TestResolverColuna:
    def test_encontra_por_alias(self):
        cabecalho = ["SOLICITACAO", "PEDIDO"]
        aliases = {"SOLICITAÇÃO": ["SOLICITAÇÃO", "SOLICITACAO"]}
        assert ip.resolver_coluna_real_import(cabecalho, "SOLICITAÇÃO", aliases) == "SOLICITACAO"

    def test_none_quando_nao_encontra(self):
        assert ip.resolver_coluna_real_import(["PEDIDO"], "FORNECEDOR", {}) is None

    def test_construir_lookup_campo(self):
        aliases = {"SOLICITAÇÃO": ["SOLICITACAO"]}
        lookup = ip.construir_lookup_campo_import(["SOLICITAÇÃO", "PEDIDO"], aliases)
        assert lookup[ip.normalizar_nome_import("SOLICITACAO")] == "SOLICITAÇÃO"
        assert lookup[ip.normalizar_nome_import("PEDIDO")] == "PEDIDO"


# ---------------------------------------------------------------------------
# detectar_tipo_arquivo_import - le a assinatura (cabecalho na 2a linha)
# ---------------------------------------------------------------------------

def _montar_xlsx(colunas_cabecalho, linha_titulo="Relatorio Totvs"):
    """Monta um xlsx em memoria no mesmo formato do export do TOTVS: uma
    linha de titulo (ignorada), depois o cabecalho real, depois os dados."""
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        pd.DataFrame([colunas_cabecalho]).to_excel(
            writer, index=False, header=False, startrow=1
        )
        pd.DataFrame([[linha_titulo] + [""] * (len(colunas_cabecalho) - 1)]).to_excel(
            writer, index=False, header=False, startrow=0
        )
    buf.seek(0)
    return buf


class TestDetectarTipoArquivo:
    def test_reconhece_pedidos(self):
        arquivo = _montar_xlsx(["Numero", "Dt. Dig.Nota", "Nome Fornece"])
        assert ip.detectar_tipo_arquivo_import(arquivo) == "PC"

    def test_reconhece_solicitacoes(self):
        arquivo = _montar_xlsx(["Numero da SC", "Cod SC. SCM", "Produto"])
        assert ip.detectar_tipo_arquivo_import(arquivo) == "SC"

    def test_layout_desconhecido(self):
        arquivo = _montar_xlsx(["Coluna A", "Coluna B"])
        assert ip.detectar_tipo_arquivo_import(arquivo) is None

    def test_reposiciona_cursor_no_inicio_do_arquivo(self):
        """A funcao deve deixar o arquivo pronto pra ser lido de novo depois
        (processar_arquivo_pc_import faz outro read_excel em seguida)."""
        arquivo = _montar_xlsx(["Numero", "Dt. Dig.Nota"])
        ip.detectar_tipo_arquivo_import(arquivo)
        assert arquivo.tell() == 0


# ---------------------------------------------------------------------------
# processar_linhas_import - motor de dedup/atualizacao
# ---------------------------------------------------------------------------

MAPA_SIMPLES = {
    "PEDIDO": {"origem": "Numero", "tipo": "inteiro"},
    "PRODUTO": {"origem": "Produto", "tipo": "produto"},
    "ENTREGA": {"origem": "Dt. Dig.Nota", "tipo": "data"},
    "PREVISÃO DE ENTREGA": {"origem": "Dt. Entrega", "tipo": "data"},
}
CABECALHO_DESTINO = ["PEDIDO", "PRODUTO", "ENTREGA", "PREVISÃO DE ENTREGA", "STATUS"]
CHAVE = ("PEDIDO", "PRODUTO")


def _df_origem(linhas):
    return pd.DataFrame(linhas)


class TestNormalizarColunasDescricaoPc:
    # Caso real, 2026-10-01: Pedidos 180691/180698/180713/180714 vieram com
    # CONDIÇÃO PAGAMENTO = Descricao do item, e DESCRICAO em branco - o
    # arquivo do Totvs so tinha UMA coluna "Descricao" (a coluna "Condição
    # Pagamento" tinha sido tirada do browse, ver conversa 2026-09-28), mas
    # o mapa (MAPA_PEDIDOS_IMPORT) sempre esperou DUAS ("Descricao" =
    # condicao, "Descricao.1" = item real).

    def test_uma_so_descricao_vira_descricao_1_e_descricao_fica_em_branco(self):
        df = pd.DataFrame({"Produto": ["0001"], "Descricao": ["BOTINA SEGUR ELETRICISTA"]})
        resultado = ip.normalizar_colunas_descricao_pc_import(df)
        assert resultado["Descricao"].tolist() == [""]
        assert resultado["Descricao.1"].tolist() == ["BOTINA SEGUR ELETRICISTA"]

    def test_duas_descricoes_nao_mexe_em_nada(self):
        df = pd.DataFrame({
            "Produto": ["0001"],
            "Descricao": ["30 DIAS D"],
            "Descricao.1": ["BOTINA SEGUR ELETRICISTA"],
        })
        resultado = ip.normalizar_colunas_descricao_pc_import(df)
        assert resultado["Descricao"].tolist() == ["30 DIAS D"]
        assert resultado["Descricao.1"].tolist() == ["BOTINA SEGUR ELETRICISTA"]

    def test_sem_nenhuma_descricao_nao_quebra(self):
        df = pd.DataFrame({"Produto": ["0001"]})
        resultado = ip.normalizar_colunas_descricao_pc_import(df)
        assert "Descricao" not in resultado.columns
        assert "Descricao.1" not in resultado.columns


class TestProcessarLinhasImportLinhaNova:
    def test_linha_nova_sem_indice_existente(self):
        df = _df_origem([{"Numero": 100, "Produto": "5", "Dt. Dig.Nota": "", "Dt. Entrega": pd.Timestamp("2026-09-10")}])
        novas, atualizacoes, dup, atualizadas, chaves = ip.processar_linhas_import(
            df, MAPA_SIMPLES, CABECALHO_DESTINO, {}, [], CHAVE, indice_existentes={},
        )
        assert dup == 0
        assert atualizadas == 0
        assert len(novas) == 1
        linha = novas[0]
        assert linha[CABECALHO_DESTINO.index("PEDIDO")] == "100"
        assert linha[CABECALHO_DESTINO.index("PRODUTO")] == "0000000005"
        assert linha[CABECALHO_DESTINO.index("PREVISÃO DE ENTREGA")] == "10/09/2026"

    def test_linha_sem_chave_completa_e_duplicada(self):
        df = _df_origem([{"Numero": "", "Produto": "5", "Dt. Dig.Nota": "", "Dt. Entrega": ""}])
        novas, atualizacoes, dup, atualizadas, chaves = ip.processar_linhas_import(
            df, MAPA_SIMPLES, CABECALHO_DESTINO, {}, [], CHAVE, indice_existentes={},
        )
        assert novas == []
        assert dup == 1


class TestProcessarLinhasImportAtualizacao:
    def _indice_existente(self, row_num=5, **valores_atuais):
        chave = (valores_atuais.get("PEDIDO", ""), valores_atuais.get("PRODUTO", ""))
        base = {c: "" for c in CABECALHO_DESTINO}
        base.update(valores_atuais)
        return {chave: {"row_num": row_num, "valores": base}}

    def test_entrega_sempre_sobrescreve_mesmo_com_valor_antigo(self):
        indice = self._indice_existente(PEDIDO="100", PRODUTO="0000000005", ENTREGA="01/01/2026")
        df = _df_origem([{"Numero": 100, "Produto": "5", "Dt. Dig.Nota": pd.Timestamp("2026-09-10"), "Dt. Entrega": ""}])
        novas, atualizacoes, dup, atualizadas, chaves = ip.processar_linhas_import(
            df, MAPA_SIMPLES, CABECALHO_DESTINO, {}, [], CHAVE, indice_existentes=indice,
            campos_sempre_sobrescreve=("ENTREGA",),
        )
        assert novas == []
        assert atualizadas == 1
        col_entrega = CABECALHO_DESTINO.index("ENTREGA") + 1
        assert (5, col_entrega, "10/09/2026") in atualizacoes

    def test_campo_ja_preenchido_nao_e_sobrescrito(self):
        indice = self._indice_existente(
            PEDIDO="100", PRODUTO="0000000005", **{"PREVISÃO DE ENTREGA": "01/01/2026"}
        )
        df = _df_origem([{"Numero": 100, "Produto": "5", "Dt. Dig.Nota": "", "Dt. Entrega": "2026-09-10"}])
        novas, atualizacoes, dup, atualizadas, chaves = ip.processar_linhas_import(
            df, MAPA_SIMPLES, CABECALHO_DESTINO, {}, [], CHAVE, indice_existentes=indice,
        )
        assert novas == []
        assert atualizadas == 0
        assert dup == 1
        assert atualizacoes == []

    def test_status_forcado_para_atendido_quando_entrega_definida_agora(self):
        indice = self._indice_existente(PEDIDO="100", PRODUTO="0000000005", STATUS="PENDENTE")
        df = _df_origem([{"Numero": 100, "Produto": "5", "Dt. Dig.Nota": pd.Timestamp("2026-09-10"), "Dt. Entrega": ""}])
        novas, atualizacoes, dup, atualizadas, chaves = ip.processar_linhas_import(
            df, MAPA_SIMPLES, CABECALHO_DESTINO, {}, [], CHAVE, indice_existentes=indice,
            campo_status="STATUS", campos_sempre_sobrescreve=("ENTREGA",),
        )
        col_status = CABECALHO_DESTINO.index("STATUS") + 1
        assert (5, col_status, ip.STATUS_ATENDIDO_IMPORT) in atualizacoes

    def test_campos_obrigatorios_ausentes_conta_como_duplicada(self):
        df = _df_origem([{"Numero": 100, "Produto": "", "Dt. Dig.Nota": "", "Dt. Entrega": ""}])
        novas, atualizacoes, dup, atualizadas, chaves = ip.processar_linhas_import(
            df, MAPA_SIMPLES, CABECALHO_DESTINO, {}, [], CHAVE, indice_existentes={},
            campos_obrigatorios=("PRODUTO",),
        )
        assert novas == []
        assert dup == 1


# ---------------------------------------------------------------------------
# detectar_pedidos_excluidos_import
# ---------------------------------------------------------------------------

class TestDetectarPedidosExcluidos:
    CABECALHO = ["PEDIDO", "PRODUTO", "STATUS", "DATA PEDIDO", "ENTREGA"]

    def _hoje_menos(self, dias):
        from datetime import datetime, timedelta
        return (datetime.now().date() - timedelta(days=dias)).strftime("%d/%m/%Y")

    def test_marca_excluido_quando_some_do_arquivo_e_dentro_da_janela(self):
        indice = {
            ("100", "0000000005"): {
                "row_num": 3,
                "valores": {"PEDIDO": "100", "PRODUTO": "0000000005", "STATUS": "PENDENTE",
                            "DATA PEDIDO": self._hoje_menos(5), "ENTREGA": ""},
            }
        }
        # Um pedido que veio no arquivo: sem isso o arquivo parece parcial.
        indice[("999", "0000000005")] = {"row_num": 99, "valores": {"PEDIDO": "999", "PRODUTO": "0000000005",
            "STATUS": "APROVADO", "DATA PEDIDO": self._hoje_menos(5), "ENTREGA": ""}}
        atualizacoes = ip.detectar_pedidos_excluidos_import(indice, chaves_deste_arquivo={("999", "0000000005")}, cabecalho_real=self.CABECALHO)
        assert len(atualizacoes) == 1
        row_num, col, valor = atualizacoes[0]
        assert row_num == 3
        assert valor == ip.STATUS_EXCLUIDO_TOTVS_IMPORT

    def test_nao_marca_se_veio_no_arquivo_deste_ciclo(self):
        chave = ("100", "0000000005")
        indice = {
            chave: {
                "row_num": 3,
                "valores": {"PEDIDO": "100", "PRODUTO": "0000000005", "STATUS": "PENDENTE",
                            "DATA PEDIDO": self._hoje_menos(5), "ENTREGA": ""},
            }
        }
        atualizacoes = ip.detectar_pedidos_excluidos_import(indice, chaves_deste_arquivo={chave}, cabecalho_real=self.CABECALHO)
        assert atualizacoes == []

    def test_nao_marca_se_ja_tem_entrega(self):
        indice = {
            ("100", "0000000005"): {
                "row_num": 3,
                "valores": {"PEDIDO": "100", "PRODUTO": "0000000005", "STATUS": "PENDENTE",
                            "DATA PEDIDO": self._hoje_menos(5), "ENTREGA": "10/09/2026"},
            }
        }
        atualizacoes = ip.detectar_pedidos_excluidos_import(indice, chaves_deste_arquivo=set(), cabecalho_real=self.CABECALHO)
        assert atualizacoes == []

    def test_nao_marca_se_status_ja_e_terminal(self):
        indice = {
            ("100", "0000000005"): {
                "row_num": 3,
                "valores": {"PEDIDO": "100", "PRODUTO": "0000000005", "STATUS": "CANCELADO",
                            "DATA PEDIDO": self._hoje_menos(5), "ENTREGA": ""},
            }
        }
        atualizacoes = ip.detectar_pedidos_excluidos_import(indice, chaves_deste_arquivo=set(), cabecalho_real=self.CABECALHO)
        assert atualizacoes == []

    def test_nao_marca_fora_da_janela_de_dias(self):
        indice = {
            ("100", "0000000005"): {
                "row_num": 3,
                "valores": {"PEDIDO": "100", "PRODUTO": "0000000005", "STATUS": "PENDENTE",
                            "DATA PEDIDO": self._hoje_menos(120), "ENTREGA": ""},
            }
        }
        atualizacoes = ip.detectar_pedidos_excluidos_import(indice, chaves_deste_arquivo=set(), cabecalho_real=self.CABECALHO)
        assert atualizacoes == []

    def test_arquivo_parcial_nao_marca_ninguem(self):
        # Caso real 05/11/2026: MATA121 com 2 linhas marcou 1.114 como excluidas.
        indice = {
            (str(n), "0000000005"): {
                "row_num": n,
                "valores": {"PEDIDO": str(n), "PRODUTO": "0000000005", "STATUS": "ENVIADO AO FORNECEDOR",
                            "DATA PEDIDO": self._hoje_menos(10), "ENTREGA": ""},
            }
            for n in range(100, 110)
        }
        atualizacoes = ip.detectar_pedidos_excluidos_import(
            indice, chaves_deste_arquivo={("100", "0000000005"), ("101", "0000000005")}, cabecalho_real=self.CABECALHO)
        assert atualizacoes == []

    def test_arquivo_completo_marca_so_quem_sumiu(self):
        indice = {
            (str(n), "0000000005"): {
                "row_num": n,
                "valores": {"PEDIDO": str(n), "PRODUTO": "0000000005", "STATUS": "ENVIADO AO FORNECEDOR",
                            "DATA PEDIDO": self._hoje_menos(10), "ENTREGA": ""},
            }
            for n in range(100, 110)
        }
        chaves = {(str(n), "0000000005") for n in range(100, 109)}
        atualizacoes = ip.detectar_pedidos_excluidos_import(indice, chaves_deste_arquivo=chaves, cabecalho_real=self.CABECALHO)
        assert [r for r, _, _ in atualizacoes] == [109]

    def test_marca_excluido_com_50_dias_mesmo_enviado_ao_fornecedor(self):
        # Caso real 180211: 50 dias, ENVIADO AO FORNECEDOR, sumiu do MATA121.
        indice = {
            ("180211", "0000008211"): {
                "row_num": 7244,
                "valores": {"PEDIDO": "180211", "PRODUTO": "0000008211", "STATUS": "ENVIADO AO FORNECEDOR",
                            "DATA PEDIDO": self._hoje_menos(50), "ENTREGA": ""},
            }
        }
        # Um pedido que veio no arquivo: sem isso o arquivo parece parcial.
        indice[("999", "0000000005")] = {"row_num": 99, "valores": {"PEDIDO": "999", "PRODUTO": "0000000005",
            "STATUS": "APROVADO", "DATA PEDIDO": self._hoje_menos(5), "ENTREGA": ""}}
        atualizacoes = ip.detectar_pedidos_excluidos_import(indice, chaves_deste_arquivo={("999", "0000000005")}, cabecalho_real=self.CABECALHO)
        assert [(r, v) for r, _, v in atualizacoes] == [(7244, ip.STATUS_EXCLUIDO_TOTVS_IMPORT)]


# ---------------------------------------------------------------------------
# detectar_pedidos_duplicados_import
# ---------------------------------------------------------------------------

class TestDetectarPedidosDuplicados:
    CABECALHO = ["PEDIDO", "PRODUTO", "STATUS", "FORNECEDOR"]

    def test_sem_duplicata_devolve_lista_vazia(self):
        ws = _FakeWorksheetComDados([
            self.CABECALHO,
            ["180291", "0000003149", "APROVADO", "FAYAMO"],
            ["180291", "0000003695", "APROVADO", "FAYAMO"],
        ])
        assert ip.detectar_pedidos_duplicados_import(ws) == []

    def test_detecta_mesma_chave_pedido_produto_em_duas_linhas(self):
        ws = _FakeWorksheetComDados([
            self.CABECALHO,
            ["180291", "0000003149", "APROVADO", "FAYAMO"],
            ["180299", "0000000352", "APROVADO", "AUTOTRAC"],
            ["180291", "0000003149", "ENVIADO AO FINANCEIRO", "FAYAMO"],
        ])
        duplicados = ip.detectar_pedidos_duplicados_import(ws)
        assert len(duplicados) == 1
        d = duplicados[0]
        assert d["pedido"] == "180291"
        assert d["produto"] == "0000003149"
        assert d["linhas"] == [2, 4]
        assert d["fornecedor"] == "FAYAMO"
        assert d["status"] == "APROVADO"  # reporta o status da primeira ocorrência

    def test_normaliza_produto_sem_zero_a_esquerda_pra_comparar(self):
        # Caso real: uma linha com PRODUTO já formatado ("0000003149") e outra
        # com o zero à esquerda perdido ("3149", ex.: célula virou número no
        # Sheets) ainda contam como a MESMA chave duplicada.
        ws = _FakeWorksheetComDados([
            self.CABECALHO,
            ["180291", "0000003149", "APROVADO", "FAYAMO"],
            ["180291", "3149", "ENVIADO AO FINANCEIRO", "FAYAMO"],
        ])
        duplicados = ip.detectar_pedidos_duplicados_import(ws)
        assert len(duplicados) == 1
        assert duplicados[0]["linhas"] == [2, 3]

    def test_tres_copias_da_mesma_chave_conta_como_um_grupo_com_tres_linhas(self):
        ws = _FakeWorksheetComDados([
            self.CABECALHO,
            ["180291", "0000003149", "APROVADO", "FAYAMO"],
            ["180291", "0000003149", "APROVADO", "FAYAMO"],
            ["180291", "0000003149", "ENVIADO AO FINANCEIRO", "FAYAMO"],
        ])
        duplicados = ip.detectar_pedidos_duplicados_import(ws)
        assert len(duplicados) == 1
        assert duplicados[0]["linhas"] == [2, 3, 4]

    def test_planilha_vazia_devolve_lista_vazia(self):
        ws = _FakeWorksheetComDados([])
        assert ip.detectar_pedidos_duplicados_import(ws) == []

    def test_linha_sem_pedido_ou_produto_e_ignorada(self):
        ws = _FakeWorksheetComDados([
            self.CABECALHO,
            ["", "0000003149", "APROVADO", "FAYAMO"],
            ["180291", "", "APROVADO", "FAYAMO"],
        ])
        assert ip.detectar_pedidos_duplicados_import(ws) == []


class TestDetectarPedidosDuplicadosComSolicitacaoEQtd:
    # Caso real, 2026-09-30: mesmo Pedido+Produto pode legitimamente
    # consolidar Solicitações diferentes (cada uma com sua própria QTD) - não
    # é cópia acidental, e não deve entrar no relatório de duplicados.
    CABECALHO = ["PEDIDO", "PRODUTO", "STATUS", "FORNECEDOR", "SOLICITAÇÃO", "QTD"]

    def test_mesma_solicitacao_e_qtd_ainda_e_reportada(self):
        ws = _FakeWorksheetComDados([
            self.CABECALHO,
            ["180291", "0000003149", "APROVADO", "FAYAMO", "141535", "30"],
            ["180291", "0000003149", "APROVADO", "FAYAMO", "141535", "30"],
        ])
        duplicados = ip.detectar_pedidos_duplicados_import(ws)
        assert len(duplicados) == 1
        assert duplicados[0]["linhas"] == [2, 3]

    def test_solicitacao_diferente_nao_e_reportada(self):
        ws = _FakeWorksheetComDados([
            self.CABECALHO,
            ["175435", "0000003588", "ATENDIDO", "LUANJO", "139644", "8"],
            ["175435", "0000003588", "ATENDIDO", "LUANJO", "139501", "1"],
        ])
        assert ip.detectar_pedidos_duplicados_import(ws) == []

    def test_qtd_diferente_mesma_solicitacao_nao_e_reportada(self):
        ws = _FakeWorksheetComDados([
            self.CABECALHO,
            ["179727", "0000008055", "ATENDIDO", "REI DAS MANGUEIRAS", "141228", "21"],
            ["179727", "0000008055", "ATENDIDO", "REI DAS MANGUEIRAS", "141228", "40"],
        ])
        assert ip.detectar_pedidos_duplicados_import(ws) == []

    def test_grupo_de_tres_com_uma_solicitacao_diferente_nao_e_reportado(self):
        ws = _FakeWorksheetComDados([
            self.CABECALHO,
            ["180291", "0000003149", "APROVADO", "FAYAMO", "141535", "30"],
            ["180291", "0000003149", "APROVADO", "FAYAMO", "141535", "30"],
            ["180291", "0000003149", "APROVADO", "FAYAMO", "999999", "30"],
        ])
        assert ip.detectar_pedidos_duplicados_import(ws) == []


# ---------------------------------------------------------------------------
# Fronteira com Google Sheets (gspread) - usando stubs, sem rede
# ---------------------------------------------------------------------------

class _FakeWorksheet:
    def __init__(self):
        self.append_rows_chamado = None
        self.update_cells_chamado = None

    def append_rows(self, linhas, value_input_option="RAW"):
        self.append_rows_chamado = linhas

    def update_cells(self, celulas, value_input_option="RAW"):
        self.update_cells_chamado = celulas


class TestAplicarNoGoogleSheets:
    def test_so_chama_append_quando_ha_linhas_novas(self):
        ws = _FakeWorksheet()
        ip.aplicar_no_google_sheets_import(ws, [["a", "b"]], [])
        assert ws.append_rows_chamado == [["a", "b"]]
        assert ws.update_cells_chamado is None

    def test_so_chama_update_quando_ha_atualizacoes(self):
        ws = _FakeWorksheet()
        ip.aplicar_no_google_sheets_import(ws, [], [(2, 3, "valor")])
        assert ws.append_rows_chamado is None
        assert len(ws.update_cells_chamado) == 1
        celula = ws.update_cells_chamado[0]
        assert (celula.row, celula.col, celula.value) == (2, 3, "valor")

    def test_nao_chama_nada_quando_vazio(self):
        ws = _FakeWorksheet()
        ip.aplicar_no_google_sheets_import(ws, [], [])
        assert ws.append_rows_chamado is None
        assert ws.update_cells_chamado is None


class _FakeWorksheetComDados:
    def __init__(self, dados):
        self._dados = dados
        self.update_cells_chamado = None

    def get_all_values(self):
        return self._dados

    def update_cells(self, celulas, value_input_option="RAW"):
        self.update_cells_chamado = celulas


class _FakeSpreadsheetComAbas:
    def __init__(self, abas: dict):
        self._abas = abas

    def worksheet(self, nome):
        return self._abas[nome]


class TestSincronizarStatusCompraDireta:
    CABECALHO_SOL = ["SOLICITAÇÃO", "ITEM SC", "PEDIDO", "STATUS", "CRITICIDADE"]
    CABECALHO_PED = ["STATUS", "SOLICITAÇÃO", "PEDIDO", "FORNECEDOR"]

    def _montar(self, linhas_sol, linhas_ped):
        ws_sol = _FakeWorksheetComDados([self.CABECALHO_SOL, *linhas_sol])
        ws_ped = _FakeWorksheetComDados([self.CABECALHO_PED, *linhas_ped])
        sheet = _FakeSpreadsheetComAbas({"Solicitacoes": ws_sol, "Pedidos": ws_ped})
        return sheet, ws_sol, ws_ped

    def test_marca_compra_direta_sobrescrevendo_status_existente(self):
        sheet, ws_sol, ws_ped = self._montar(
            linhas_sol=[["140380", "1", "177074", "", "COMPRA DIRETA"]],
            linhas_ped=[["ATENDIDO", "140380", "177074", "FORNECEDOR X"]],
        )
        total = ip.sincronizar_status_compra_direta_import(sheet)
        assert total == 1
        celulas = ws_ped.update_cells_chamado
        assert len(celulas) == 1
        assert (celulas[0].row, celulas[0].col, celulas[0].value) == (2, 1, "COMPRA DIRETA")

    def test_ja_marcado_nao_gera_atualizacao(self):
        sheet, ws_sol, ws_ped = self._montar(
            linhas_sol=[["140380", "1", "177074", "", "COMPRA DIRETA"]],
            linhas_ped=[["COMPRA DIRETA", "140380", "177074", "FORNECEDOR X"]],
        )
        total = ip.sincronizar_status_compra_direta_import(sheet)
        assert total == 0
        assert ws_ped.update_cells_chamado is None

    def test_pedido_sem_solicitacao_compra_direta_nao_muda(self):
        sheet, ws_sol, ws_ped = self._montar(
            linhas_sol=[["140380", "1", "177074", "", "URGENTE"]],
            linhas_ped=[["ATENDIDO", "140380", "177074", "FORNECEDOR X"]],
        )
        total = ip.sincronizar_status_compra_direta_import(sheet)
        assert total == 0
        assert ws_ped.update_cells_chamado is None

    def test_casa_solicitacao_com_zfill_diferente(self):
        # aba Solicitacoes as vezes tem o numero sem zero a esquerda / com
        # sufixo .0 vindo do Excel - tem que casar mesmo assim.
        sheet, ws_sol, ws_ped = self._montar(
            linhas_sol=[["140380.0", "1", "177074", "", "COMPRA DIRETA"]],
            linhas_ped=[["ATENDIDO", "140380", "177074", "FORNECEDOR X"]],
        )
        total = ip.sincronizar_status_compra_direta_import(sheet)
        assert total == 1

    def test_aceita_criticidade_no_plural_compras_direta(self):
        # Caso real, 2026-09-30: SC 141457/PC 179785 - a fonte que alimenta
        # CRITICIDADE as vezes grava no plural ("COMPRAS DIRETA"), e a
        # sincronizacao tem que casar mesmo assim (o valor gravado em
        # Pedidos.STATUS continua singular, so a leitura aceita as duas).
        sheet, ws_sol, ws_ped = self._montar(
            linhas_sol=[["141457", "1", "179785", "", "COMPRAS DIRETA"]],
            linhas_ped=[["APROVADO", "141457", "179785", "MR COMERCIO"]],
        )
        total = ip.sincronizar_status_compra_direta_import(sheet)
        assert total == 1
        celulas = ws_ped.update_cells_chamado
        assert (celulas[0].row, celulas[0].col, celulas[0].value) == (2, 1, "COMPRA DIRETA")


class TestCompraDiretaPorCondicaoPaga:
    CAB_SOL = ["SOLICITAÇÃO", "ITEM SC", "PEDIDO", "STATUS", "CRITICIDADE"]
    CAB_PED = ["STATUS", "SOLICITAÇÃO", "PEDIDO", "CONDIÇÃO PAGAMENTO", "ENTREGA"]

    def _montar(self, linhas_ped):
        ws_sol = _FakeWorksheetComDados([self.CAB_SOL, ["999999", "1", "1", "", "URGENTE"]])
        ws_ped = _FakeWorksheetComDados([self.CAB_PED, *linhas_ped])
        return _FakeSpreadsheetComAbas({"Solicitacoes": ws_sol, "Pedidos": ws_ped}), ws_ped

    def test_condicao_pago_vira_compra_direta(self):
        sheet, ws_ped = self._montar([["APROVADO", "140380", "177074", "PAGO", ""]])
        assert ip.sincronizar_status_compra_direta_import(sheet) == 1
        c = ws_ped.update_cells_chamado[0]
        assert (c.row, c.col, c.value) == (2, 1, "COMPRA DIRETA")

    def test_condicao_pago_com_espacos_e_minuscula(self):
        sheet, ws_ped = self._montar([["ENVIADO AO FORNECEDOR", "140380", "177074", " pago ", ""]])
        assert ip.sincronizar_status_compra_direta_import(sheet) == 1

    def test_outras_condicoes_nao_mudam(self):
        sheet, ws_ped = self._montar([["APROVADO", "140380", "177074", "A VISTA", ""], ["APROVADO", "140381", "177075", "PAGO PARCIAL", ""]])
        assert ip.sincronizar_status_compra_direta_import(sheet) == 0
        assert ws_ped.update_cells_chamado is None

    def test_pago_com_entrega_nao_e_desfeito(self):
        sheet, ws_ped = self._montar([["ATENDIDO", "140380", "177074", "PAGO", "10/10/2026"]])
        assert ip.sincronizar_status_compra_direta_import(sheet) == 0

    def test_pago_nao_sobrescreve_contrato(self):
        sheet, ws_ped = self._montar([["CONTRATO", "140380", "177074", "PAGO", ""]])
        assert ip.sincronizar_status_compra_direta_import(sheet) == 0

    def test_pago_sem_colunas_de_criticidade_na_aba_solicitacoes(self):
        ws_sol = _FakeWorksheetComDados([["SOLICITAÇÃO", "STATUS"]])
        ws_ped = _FakeWorksheetComDados([self.CAB_PED, ["APROVADO", "140380", "177074", "PAGO", ""]])
        sheet = _FakeSpreadsheetComAbas({"Solicitacoes": ws_sol, "Pedidos": ws_ped})
        assert ip.sincronizar_status_compra_direta_import(sheet) == 1


class TestRejeitarSolicitacoesAtendidasSemPedido:
    CAB_SOL = ["SOLICITAÇÃO", "ITEM SC", "PEDIDO", "PRODUTO", "STATUS"]
    CAB_PED = ["PEDIDO", "SOLICITAÇÃO", "PRODUTO", "STATUS"]

    def _montar(self, linhas_sol, linhas_ped=()):
        ws_sol = _FakeWorksheetComDados([self.CAB_SOL, *linhas_sol])
        ws_ped = _FakeWorksheetComDados([self.CAB_PED, *linhas_ped])
        return _FakeSpreadsheetComAbas({"Solicitacoes": ws_sol, "Pedidos": ws_ped}), ws_sol

    def test_atendida_sem_pedido_vira_rejeitado(self):
        sheet, ws = self._montar([["140380", "1", "", "5", "ATENDIDA"]])
        assert ip.rejeitar_solicitacoes_atendidas_sem_pedido_import(sheet) == 1
        c = ws.update_cells_chamado[0]
        assert (c.row, c.col, c.value) == (2, 5, "REJEITADO")

    def test_atendida_com_pedido_na_propria_linha_nao_muda(self):
        sheet, ws = self._montar([["140380", "1", "177074", "5", "ATENDIDA"]])
        assert ip.rejeitar_solicitacoes_atendidas_sem_pedido_import(sheet) == 0
        assert ws.update_cells_chamado is None

    def test_atendida_com_pedido_so_na_aba_pedidos_nao_muda(self):
        sheet, ws = self._montar([["140380", "1", "", "5", "ATENDIDA"]], [["177074", "140380", "5", "ATENDIDO"]])
        assert ip.rejeitar_solicitacoes_atendidas_sem_pedido_import(sheet) == 0

    def test_outros_status_sem_pedido_nao_mudam(self):
        sheet, ws = self._montar([["1", "1", "", "5", "EM COTAÇÃO"], ["2", "1", "", "5", "PARCIALMENTE ATENDIDA"], ["3", "1", "", "5", ""]])
        assert ip.rejeitar_solicitacoes_atendidas_sem_pedido_import(sheet) == 0


class TestCorrigirMarcadorPagamento:
    CAB = ["PEDIDO", "CONDIÇÃO PAGAMENTO", "PAGAMENTO"]

    def _montar(self, linhas):
        ws = _FakeWorksheetComDados([self.CAB, *linhas])
        return _FakeSpreadsheetComAbas({"Pedidos": ws}), ws

    def test_limpa_marcador_quando_condicao_a_vista(self):
        sheet, ws = self._montar([["1", "A VISTA", "------"], ["2", "A VISTA", "------"]])
        assert ip.corrigir_marcador_pagamento_import(sheet) == 2
        assert all(c.value == "" and c.col == 3 for c in ws.update_cells_chamado)

    def test_nao_mexe_em_prazo_nem_em_data_preenchida(self):
        sheet, ws = self._montar([["1", "30 DIAS D", "------"], ["2", "A VISTA", "27/10/2026"], ["3", "A VISTA", ""]])
        assert ip.corrigir_marcador_pagamento_import(sheet) == 0
        assert ws.update_cells_chamado is None


class TestErroPorValorZerado:
    CAB = ["STATUS", "SOLICITAÇÃO", "PEDIDO", "QTD", " PREÇO UNITÁRIO ", "ENTREGA"]

    def _sheet(self, linhas):
        ws = _FakeWorksheetComDados([self.CAB, *linhas])
        sol = _FakeWorksheetComDados([["SOLICITAÇÃO", "STATUS", "CRITICIDADE"]])
        return _FakeSpreadsheetComAbas({"Pedidos": ws, "Solicitacoes": sol}), ws

    def test_parser_numeros(self):
        f = ip.numero_para_float_import
        assert f("R$ 0,00") == 0 and f(" R$ 0,00 ") == 0 and f("0") == 0 and f(0.0) == 0
        assert f("R$ 343,29") == 343.29 and f("1.234,50") == 1234.5 and f("343.29") == 343.29
        assert f("") is None and f(None) is None and f("abc") is None and f(float("nan")) is None

    def test_varredura_marca_erro_preco_ou_qtd_zerados(self):
        sheet, ws = self._sheet([
            ["APROVADO", "1", "10", "5", " R$ 0,00 ", ""],
            ["APROVADO", "2", "11", "0", " R$ 10,00 ", ""],
            ["APROVADO", "3", "12", "5", " R$ 10,00 ", ""],
        ])
        assert ip.marcar_erro_valores_zerados_import(sheet) == 2
        assert [(c.row, c.value) for c in ws.update_cells_chamado] == [(2, "ERRO"), (3, "ERRO")]

    def test_excecoes_contrato_compra_direta_entrega_e_ja_erro(self):
        sheet, ws = self._sheet([
            ["CONTRATO", "1", "10", "5", " R$ 0,00 ", ""],
            ["COMPRA DIRETA", "5", "14", "5", " R$ 0,00 ", ""],
            ["ATENDIDO", "2", "11", "0", " R$ 10,00 ", "10/10/2026"],
            ["ERRO", "3", "12", "0", "R$ 0,00", ""],
            ["APROVADO", "4", "13", "", "", ""],
        ])
        assert ip.marcar_erro_valores_zerados_import(sheet) == 0
        assert ws.update_cells_chamado is None

    def test_sync_compra_direta_prevalece_sobre_erro(self):
        ws = _FakeWorksheetComDados([self.CAB + ["CONDIÇÃO PAGAMENTO"], ["ERRO", "1", "10", "5", " R$ 0,00 ", "", "PAGO"]])
        sol = _FakeWorksheetComDados([["SOLICITAÇÃO", "STATUS", "CRITICIDADE"]])
        sheet = _FakeSpreadsheetComAbas({"Pedidos": ws, "Solicitacoes": sol})
        assert ip.sincronizar_status_compra_direta_import(sheet) == 1
        assert [(c.row, c.value) for c in ws.update_cells_chamado] == [(2, "COMPRA DIRETA")]

    def test_import_compra_direta_e_contrato_prevalecem_sobre_erro(self):
        f = ip.status_forcado_por_usuario_import
        assert f({"Nome Usuario": "X", "Quantidade": 0, "Prc Unitario": 5.0}) == "ERRO"
        assert f({"Nome Usuario": "X", "Quantidade": 2, "Prc Unitario": 0.0}) == "ERRO"
        assert f({"Nome Usuario": "aprendiz.compras", "Quantidade": 2, "Prc Unitario": 0.0}) == "COMPRA DIRETA"
        assert f({"Nome Usuario": "BIANCAGEISSLER", "Quantidade": 0, "Prc Unitario": 0.0}) == "CONTRATO"
        assert f({"Nome Usuario": "X", "Quantidade": 0, "Prc Unitario": 0.0, "Dt. Dig.Nota": pd.Timestamp("2026-10-10")}) is None
        assert f({"Nome Usuario": "X", "Quantidade": 2, "Prc Unitario": 5.0}) is None
        assert f({"Nome Usuario": "X"}) is None


class TestForcarPedidoGeradoQuandoSemStatus:
    CABECALHO_SOL = ["SOLICITAÇÃO", "ITEM SC", "PEDIDO", "STATUS"]

    def _montar(self, linhas_sol):
        ws_sol = _FakeWorksheetComDados([self.CABECALHO_SOL, *linhas_sol])
        sheet = _FakeSpreadsheetComAbas({"Solicitacoes": ws_sol})
        return sheet, ws_sol

    def test_marca_pedido_gerado_quando_status_em_branco_e_pedido_preenchido(self):
        sheet, ws_sol = self._montar([["140380", "1", "177074", ""]])
        total = ip.forcar_pedido_gerado_quando_sem_status_import(sheet)
        assert total == 1
        celulas = ws_sol.update_cells_chamado
        assert len(celulas) == 1
        assert (celulas[0].row, celulas[0].col, celulas[0].value) == (2, 4, "PEDIDO GERADO")

    def test_nao_mexe_quando_pedido_tambem_esta_em_branco(self):
        sheet, ws_sol = self._montar([["140380", "1", "", ""]])
        total = ip.forcar_pedido_gerado_quando_sem_status_import(sheet)
        assert total == 0
        assert ws_sol.update_cells_chamado is None

    def test_nao_sobrescreve_status_ja_existente(self):
        sheet, ws_sol = self._montar([["140380", "1", "177074", "ATENDIDA"]])
        total = ip.forcar_pedido_gerado_quando_sem_status_import(sheet)
        assert total == 0
        assert ws_sol.update_cells_chamado is None


class TestProcessarUploadProtheus:
    def test_erro_de_conexao_retorna_ok_false(self, monkeypatch):
        def _falha():
            raise RuntimeError("sem credencial")
        monkeypatch.setattr(ip, "obter_client_gspread", _falha)
        ok, mensagem = ip.processar_upload_protheus(BytesIO(b"qualquer coisa"))
        assert ok is False
        assert "Erro ao conectar no Google Sheets" in mensagem

    def test_layout_nao_reconhecido(self, monkeypatch):
        monkeypatch.setattr(ip, "obter_client_gspread", lambda: (object(), {}))
        monkeypatch.setattr(ip, "FILE_ID", "id-fake")
        class _SpreadsheetFake:
            def open_by_key(self, *_a, **_k):
                return self
        client_fake = _SpreadsheetFake()
        monkeypatch.setattr(ip, "obter_client_gspread", lambda: (client_fake, {}))
        arquivo = _montar_xlsx(["Coluna A", "Coluna B"])
        ok, mensagem = ip.processar_upload_protheus(arquivo)
        assert ok is False
        assert "não reconhecido" in mensagem


# ---------------------------------------------------------------------------
# Cenario de negocio real: reimportar um Pedido que ANTES estava com datas em
# branco (aprovacao/entrega pendentes) e o arquivo novo do Totvs ja traz essas
# datas preenchidas - a celula vazia deve ser preenchida E o Status deve ser
# recalculado de acordo. Usa o MAPA_PEDIDOS_IMPORT real (nao um mapa
# simplificado), pra validar o comportamento de ponta a ponta como ele
# realmente roda em processar_arquivo_pc_import.
# ---------------------------------------------------------------------------

CABECALHO_REAL_PEDIDOS = [
    "SOLICITAÇÃO", "PEDIDO", "CONDIÇÃO PAGAMENTO", "PAGAMENTO", "DATA PEDIDO",
    "DATA LIBERAÇÃO", "PREVISÃO DE ENTREGA", "ENTREGA", "FORNECEDOR", "GRUPO",
    "CENTRO DE CUSTO", "PRODUTO", "DESCRICAO", "UM", "QTD", "QTD ENTREGUE",
    "PREÇO UNITÁRIO", "VALOR TOTAL", "STATUS", "ENVIO", "LOGISTICA",
]


def _linha_origem_pedido(**overrides):
    base = {
        "Numero da SC": "3419", "Numero": 100, "Descricao": "A VISTA",
        "Data Emissao": pd.Timestamp("2026-09-01"), "Dt Lib. PC": "",
        "Dt. Entrega": "", "Dt. Dig.Nota": "", "Nome Fornece": "Fornecedor X",
        "Grupo": "G1", "Centro Custo": "1200", "Produto": 5,
        "Descricao.1": "Parafuso", "Unidade": "UN", "Quantidade": 10,
        "Prc Unitario": 2.5, "Vlr.Total": 25.0, "Status Aprov": "Pendente",
    }
    base.update(overrides)
    return pd.DataFrame([base])


def _indice_pedido_existente(row_num=8, **valores_atuais):
    base = {c: "" for c in CABECALHO_REAL_PEDIDOS}
    base.update(valores_atuais)
    chave = (base["PEDIDO"], base["PRODUTO"])
    return {chave: {"row_num": row_num, "valores": base}}


def _rodar_import_pedidos(df_origem, indice_existentes):
    return ip.processar_linhas_import(
        df_origem, ip.MAPA_PEDIDOS_IMPORT, CABECALHO_REAL_PEDIDOS,
        ip.ALIASES_PEDIDOS_IMPORT, ip.CAMPOS_MANUAIS_PEDIDOS_IMPORT,
        ip.CHAVE_PEDIDOS_IMPORT, indice_existentes,
        campo_status="STATUS", calcular_status=ip.valor_status_origem_import,
        gatilho_status=ip.STATUS_GATILHO_SUBSTITUICAO_IMPORT,
        campos_obrigatorios=ip.CAMPOS_OBRIGATORIOS_PEDIDOS_IMPORT,
        campos_sempre_sobrescreve=ip.CAMPOS_SEMPRE_SOBRESCREVE_PEDIDOS_IMPORT,
    )


class TestPedidoSemSolicitacao:
    """Pedido lancado direto no Totvs, sem SC (ex.: 181787): a linha tem que
    entrar no import e contar como presente no arquivo - senao o pedido some
    da atualizacao e ainda vira EXCLUIDO DO TOTVS."""

    def test_pedido_sem_sc_e_importado_e_conta_como_presente(self):
        novas, _, _, _, chaves = _rodar_import_pedidos(_linha_origem_pedido(**{"Numero da SC": ""}), {})
        assert len(novas) == 1
        assert [c[0] for c in chaves] == ["100"]


class TestReimportacaoPreenchendoCelulasVazias:
    """Reproduz o pedido do usuario: reimportar um arquivo mais recente do
    Totvs deve preencher campos de data que antes estavam em branco E
    atualizar o Status de acordo - sem sobrescrever o que ja tinha valor."""

    def test_data_liberacao_preenche_e_status_vira_aprovado(self):
        """Pedido estava 'Em Aprovação', sem Data Liberação (nosso campo mais
        proximo de 'data de aprovacao' na aba Pedidos). O arquivo novo traz
        a Data Liberação preenchida e Status Aprov='Aprovado' - a celula
        vazia deve ser preenchida e o Status deve mudar pra 'APROVADO'."""
        indice = _indice_pedido_existente(
            PEDIDO="100", PRODUTO="0000000005", SOLICITAÇÃO="003419",
            **{"DATA PEDIDO": "01/09/2026", "DATA LIBERAÇÃO": "", "STATUS": "Em Aprovação"},
        )
        df = _linha_origem_pedido(**{"Dt Lib. PC": pd.Timestamp("2026-09-05"), "Status Aprov": "Aprovado"})
        novas, atualizacoes, dup, atualizadas, _ = _rodar_import_pedidos(df, indice)

        assert novas == []
        assert atualizadas == 1
        col_liberacao = CABECALHO_REAL_PEDIDOS.index("DATA LIBERAÇÃO") + 1
        col_status = CABECALHO_REAL_PEDIDOS.index("STATUS") + 1
        assert (8, col_liberacao, "05/09/2026") in atualizacoes
        assert (8, col_status, "APROVADO") in atualizacoes

    def test_data_liberacao_diferente_e_sobrescrita_pelo_totvs(self):
        """Caso 181815: painel com 09/11, Totvs reaprovou em 12/11 - vale o Totvs.
        Arquivo sem Dt Lib. PC nao apaga a data que ja existe."""
        indice = _indice_pedido_existente(
            PEDIDO="100", PRODUTO="0000000005", SOLICITAÇÃO="003419",
            **{"DATA PEDIDO": "01/09/2026", "DATA LIBERAÇÃO": "09/11/2026", "STATUS": "APROVADO"},
        )
        col_liberacao = CABECALHO_REAL_PEDIDOS.index("DATA LIBERAÇÃO") + 1
        df = _linha_origem_pedido(**{"Dt Lib. PC": pd.Timestamp("2026-11-12"), "Status Aprov": "Aprovado"})
        _, atualizacoes, _, _, _ = _rodar_import_pedidos(df, indice)
        assert (8, col_liberacao, "12/11/2026") in atualizacoes

        df_vazio = _linha_origem_pedido(**{"Dt Lib. PC": "", "Status Aprov": "Aprovado"})
        _, atualizacoes, _, _, _ = _rodar_import_pedidos(df_vazio, indice)
        assert not any(a[1] == col_liberacao for a in atualizacoes)

    def test_entrega_preenche_e_forca_status_atendido(self):
        """Pedido ja aprovado, com Previsão De Entrega definida, mas sem
        Entrega ainda. Arquivo novo traz a Entrega (Dt. Dig.Nota) - deve
        preencher a celula vazia e forcar Status = ATENDIDO, sem tocar na
        Previsão De Entrega que ja tinha valor."""
        indice = _indice_pedido_existente(
            PEDIDO="200", PRODUTO="0000000007", SOLICITAÇÃO="003420",
            **{"PREVISÃO DE ENTREGA": "10/09/2026", "ENTREGA": "", "STATUS": "Aprovado"},
        )
        df = _linha_origem_pedido(
            Numero=200, Produto=7,
            **{"Dt. Entrega": pd.Timestamp("2026-09-30"),  # ignorado - campo ja preenchido
               "Dt. Dig.Nota": pd.Timestamp("2026-09-12"), "Status Aprov": "Não possui controle de Aprovação"},
        )
        novas, atualizacoes, dup, atualizadas, _ = _rodar_import_pedidos(df, indice)

        col_entrega = CABECALHO_REAL_PEDIDOS.index("ENTREGA") + 1
        col_previsao = CABECALHO_REAL_PEDIDOS.index("PREVISÃO DE ENTREGA") + 1
        col_status = CABECALHO_REAL_PEDIDOS.index("STATUS") + 1
        assert (8, col_entrega, "12/09/2026") in atualizacoes
        assert not any(c == col_previsao for _, c, _ in atualizacoes), (
            "Previsão De Entrega ja tinha valor - nao deveria ser sobrescrita"
        )
        assert (8, col_status, ip.STATUS_ATENDIDO_IMPORT) in atualizacoes

    def test_aprovacao_e_entrega_no_mesmo_ciclo_gera_duas_atualizacoes_de_status(self):
        """Caso raro mas possivel: o Pedido pula direto de 'Em Aprovação'
        pra entregue num unico ciclo de importacao (ex: reimportacao depois
        de varios dias). O motor enfileira DUAS atualizacoes pra STATUS na
        mesma celula (APROVADO, depois ATENDIDO) - documentando esse
        comportamento aqui. O valor que realmente fica gravado no Google
        Sheets depende da ordem em que aplicar_no_google_sheets_import monta
        o lote (ultima entrada da lista vence - ver teste abaixo que prova
        isso via gspread de verdade)."""
        indice = _indice_pedido_existente(
            PEDIDO="300", PRODUTO="0000000009", SOLICITAÇÃO="003421",
            **{"DATA LIBERAÇÃO": "", "ENTREGA": "", "STATUS": "Em Aprovação"},
        )
        df = _linha_origem_pedido(
            Numero=300, Produto=9,
            **{"Dt Lib. PC": pd.Timestamp("2026-09-05"),
               "Dt. Dig.Nota": pd.Timestamp("2026-09-12"),
               "Status Aprov": "Aprovado"},
        )
        novas, atualizacoes, dup, atualizadas, _ = _rodar_import_pedidos(df, indice)

        col_status = CABECALHO_REAL_PEDIDOS.index("STATUS") + 1
        status_queued = [valor for row, col, valor in atualizacoes if col == col_status]
        assert status_queued == ["APROVADO", ip.STATUS_ATENDIDO_IMPORT], (
            "Duas atualizacoes de Status ficam enfileiradas pra mesma celula "
            "quando aprovacao e entrega chegam juntas - ver proximo teste "
            "pra ver qual valor realmente e gravado no Sheets."
        )

    def test_valor_final_gravado_quando_ha_duas_atualizacoes_na_mesma_celula(self):
        """Prova, usando o proprio gspread (nao uma suposicao), qual valor
        fica de pe quando duas atualizacoes de Status colidem na mesma
        celula na mesma chamada: a API do Sheets recebe um retangulo de
        valores (values_update) montado por gspread.utils.cell_list_to_rect,
        que usa um dict por (linha,coluna) - a ULTIMA Cell da lista pra
        aquela posicao vence. Como o codigo sempre acrescenta a atualizacao
        de ATENDIDO depois da de APROVADO (ver processar_linhas_import), o
        resultado final e ATENDIDO - o que, nesse caso, e o status
        semanticamente correto (o pedido foi entregue)."""
        import gspread.utils as gspread_utils

        indice = _indice_pedido_existente(
            PEDIDO="300", PRODUTO="0000000009", SOLICITAÇÃO="003421",
            **{"DATA LIBERAÇÃO": "", "ENTREGA": "", "STATUS": "Em Aprovação"},
        )
        df = _linha_origem_pedido(
            Numero=300, Produto=9,
            **{"Dt Lib. PC": pd.Timestamp("2026-09-05"),
               "Dt. Dig.Nota": pd.Timestamp("2026-09-12"),
               "Status Aprov": "Aprovado"},
        )
        _, atualizacoes, _, _, _ = _rodar_import_pedidos(df, indice)

        celulas = [ip.gspread.Cell(row, col, valor) for row, col, valor in atualizacoes]
        retangulo = gspread_utils.cell_list_to_rect(celulas)

        col_status = CABECALHO_REAL_PEDIDOS.index("STATUS") + 1
        row_offset = min(c.row for c in celulas)
        col_offset = min(c.col for c in celulas)
        valor_final_status = retangulo[8 - row_offset][col_status - col_offset]
        assert valor_final_status == ip.STATUS_ATENDIDO_IMPORT


# ---------------------------------------------------------------------------
# Correcao de Descricao via Solicitacoes: o relatorio "Listagem do Browse" de
# Pedidos do proprio Totvs as vezes repete a Descricao do primeiro item
# quando varias Solicitacoes diferentes sao consolidadas num mesmo Pedido
# (visto ao vivo no PEDIDO 180032 - 7 itens bem diferentes, todos com a
# Descricao do primeiro). A aba Solicitacoes vem de outro relatorio do Totvs
# que nao tem esse problema, entao serve de fonte confiavel pra corrigir.
# ---------------------------------------------------------------------------

class TestCorrecaoDescricaoViaSolicitacoes:
    def test_usa_descricao_da_solicitacao_quando_existe_correcao(self):
        correcao = {("003419", "0000000005"): "Descricao correta da SC"}
        df = _linha_origem_pedido()
        novas, _, _, _, _ = ip.processar_linhas_import(
            df, ip.MAPA_PEDIDOS_IMPORT, CABECALHO_REAL_PEDIDOS,
            ip.ALIASES_PEDIDOS_IMPORT, ip.CAMPOS_MANUAIS_PEDIDOS_IMPORT,
            ip.CHAVE_PEDIDOS_IMPORT, indice_existentes={},
            campo_status="STATUS", calcular_status=ip.valor_status_origem_import,
            gatilho_status=ip.STATUS_GATILHO_SUBSTITUICAO_IMPORT,
            campos_obrigatorios=ip.CAMPOS_OBRIGATORIOS_PEDIDOS_IMPORT,
            campos_sempre_sobrescreve=ip.CAMPOS_SEMPRE_SOBRESCREVE_PEDIDOS_IMPORT,
            correcao_descricao=correcao,
        )
        assert len(novas) == 1
        assert novas[0][CABECALHO_REAL_PEDIDOS.index("DESCRICAO")] == "Descricao correta da SC"

    def test_mantem_descricao_do_arquivo_quando_nao_ha_correcao(self):
        df = _linha_origem_pedido()
        novas, _, _, _, _ = ip.processar_linhas_import(
            df, ip.MAPA_PEDIDOS_IMPORT, CABECALHO_REAL_PEDIDOS,
            ip.ALIASES_PEDIDOS_IMPORT, ip.CAMPOS_MANUAIS_PEDIDOS_IMPORT,
            ip.CHAVE_PEDIDOS_IMPORT, indice_existentes={},
            campo_status="STATUS", calcular_status=ip.valor_status_origem_import,
            gatilho_status=ip.STATUS_GATILHO_SUBSTITUICAO_IMPORT,
            campos_obrigatorios=ip.CAMPOS_OBRIGATORIOS_PEDIDOS_IMPORT,
            campos_sempre_sobrescreve=ip.CAMPOS_SEMPRE_SOBRESCREVE_PEDIDOS_IMPORT,
            correcao_descricao={("999999", "9999999999"): "Nao deveria ser usada"},
        )
        assert len(novas) == 1
        assert novas[0][CABECALHO_REAL_PEDIDOS.index("DESCRICAO")] == "Parafuso"

    def test_sem_correcao_descricao_comportamento_igual_a_antes(self):
        """Passar correcao_descricao=None (default) nao muda nada - mesmo
        resultado de sempre, usando so a Descricao do arquivo."""
        df = _linha_origem_pedido()
        novas, _, _, _, _ = _rodar_import_pedidos(df, indice_existentes={})
        assert novas[0][CABECALHO_REAL_PEDIDOS.index("DESCRICAO")] == "Parafuso"


class TestEnvioProtegeStatusDeRecalculoNaImportacao:
    """Caso real (30/09/2026): 12 pedidos (ex.: 179937) ja tinham ENVIO
    preenchido pelo Agente Pedidos Pagamento (e-mail de verdade ja enviado),
    mas uma reimportacao do Totvs recalculou o STATUS de volta pra "APROVADO"
    - ENVIO preenchido e' prova de que o pedido ja foi tratado, entao a
    importacao nunca deve recalcular o STATUS por cima disso, mesmo que o
    STATUS atual bata com o gatilho de substituicao (ex.: um branco
    reintroduzido por engano)."""

    def test_envio_preenchido_bloqueia_recalculo_mesmo_com_status_no_gatilho(self):
        indice = _indice_pedido_existente(
            PEDIDO="100", PRODUTO="0000000005", SOLICITAÇÃO="003419",
            **{"STATUS": "", "ENVIO": "08/09/2026"},  # STATUS em branco bate no gatilho
        )
        df = _linha_origem_pedido(**{"Status Aprov": "Aprovado"})
        novas, atualizacoes, dup, atualizadas, _ = _rodar_import_pedidos(df, indice)

        col_status = CABECALHO_REAL_PEDIDOS.index("STATUS") + 1
        assert not any(c == col_status for _, c, _ in atualizacoes), (
            "ENVIO ja preenchido - o STATUS nao deveria ser recalculado pela importacao"
        )

    def test_aprovado_reverte_pra_pendente_quando_totvs_reporta_isso(self):
        """Caso real (30/09/2026): 24 pedidos ficaram presos como "APROVADO"
        pra sempre porque esse status nao era gatilho de recalculo - mesmo
        depois do Totvs reverter de verdade pra "Em Aprovacao". Sem ENVIO
        preenchido (pedido ainda nao foi tratado pelo agente), o STATUS
        precisa poder regredir tambem, nao so avancar."""
        indice = _indice_pedido_existente(
            PEDIDO="102", PRODUTO="0000000008", SOLICITAÇÃO="003419",
            **{"STATUS": "APROVADO", "ENVIO": ""},
        )
        df = _linha_origem_pedido(Numero=102, Produto=8, **{"Status Aprov": "Em aprovação"})
        novas, atualizacoes, dup, atualizadas, _ = _rodar_import_pedidos(df, indice)

        col_status = CABECALHO_REAL_PEDIDOS.index("STATUS") + 1
        assert (8, col_status, ip.TEXTO_PENDENTE_APROVACAO_IMPORT.upper()) in atualizacoes

    def test_nf_digitada_vira_atendido_mesmo_com_envio_preenchido(self):
        """NF (Num da Nota + Dt. Dig.Nota) prevalece sobre a barreira do ENVIO
        e sobre o status do Totvs, mesmo entrega parcial (2026-10-28, pedido 180655)."""
        indice = _indice_pedido_existente(
            PEDIDO="104", PRODUTO="0000000010", SOLICITAÇÃO="003419",
            **{"STATUS": "ENVIADO AO FORNECEDOR", "ENVIO": "19/10/2026"},
        )
        df = _linha_origem_pedido(Numero=104, Produto=10, **{
            "Status Aprov": "Aprovado - Entregue Parcial", "Num da Nota": "000077277 - 1", "Dt. Dig.Nota": pd.Timestamp("2026-10-21")})
        _, atualizacoes, *_ = _rodar_import_pedidos(df, indice)
        col_status = CABECALHO_REAL_PEDIDOS.index("STATUS") + 1
        assert (8, col_status, "ATENDIDO") in atualizacoes

    def test_aprovado_com_envio_preenchido_nao_regride(self):
        """Mesmo cenario do teste acima, mas o pedido JA tem ENVIO preenchido
        (agente ja tratou) - a barreira do ENVIO tem que segurar mesmo com
        "Aprovado" agora sendo gatilho."""
        indice = _indice_pedido_existente(
            PEDIDO="103", PRODUTO="0000000009", SOLICITAÇÃO="003419",
            **{"STATUS": "APROVADO", "ENVIO": "08/09/2026"},
        )
        df = _linha_origem_pedido(Numero=103, Produto=9, **{"Status Aprov": "Em aprovação"})
        novas, atualizacoes, dup, atualizadas, _ = _rodar_import_pedidos(df, indice)

        col_status = CABECALHO_REAL_PEDIDOS.index("STATUS") + 1
        assert not any(c == col_status for _, c, _ in atualizacoes)

    def test_envio_vazio_nao_bloqueia_recalculo_normal(self):
        """Confirma que a barreira nova so age quando ENVIO tem valor - sem
        ENVIO, o recalculo normal de STATUS continua acontecendo (mesmo
        comportamento de antes, ja coberto pelos outros testes desta classe)."""
        indice = _indice_pedido_existente(
            PEDIDO="101", PRODUTO="0000000006", SOLICITAÇÃO="003419",
            **{"STATUS": "", "ENVIO": ""},
        )
        df = _linha_origem_pedido(Numero=101, Produto=6, **{"Status Aprov": "Aprovado", "Dt Lib. PC": pd.Timestamp("2026-09-05")})
        novas, atualizacoes, dup, atualizadas, _ = _rodar_import_pedidos(df, indice)

        col_status = CABECALHO_REAL_PEDIDOS.index("STATUS") + 1
        assert (8, col_status, "APROVADO") in atualizacoes


class TestCarregarDescricoesSolicitacoes:
    """Testes do lookup (SOLICITAÇÃO, PRODUTO) -> DESCRICAO montado a partir
    da aba Solicitacoes, com um worksheet/spreadsheet fake (sem gspread real)."""

    def _spreadsheet_fake(self, linhas, cabecalho=None):
        cabecalho = cabecalho or ["SOLICITAÇÃO", "ITEM SC", "PEDIDO", "PRODUTO", "DESCRICAO"]

        class _WorksheetFake:
            def get_all_values(self):
                return [cabecalho] + linhas

        class _SpreadsheetFake:
            def worksheet(self, nome):
                if nome != ip.ABA_SOLICITACOES_IMPORT:
                    raise ip.gspread.WorksheetNotFound(nome)
                return _WorksheetFake()

        return _SpreadsheetFake()

    def test_monta_lookup_normalizando_chaves(self):
        sh = self._spreadsheet_fake([
            ["3419", "1", "100", "5", "Descricao correta"],
        ])
        lookup = ip.carregar_descricoes_solicitacoes_import(sh)
        assert lookup == {("003419", "0000000005"): "Descricao correta"}

    def test_aba_solicitacoes_inexistente_devolve_vazio(self):
        class _SpreadsheetSemAba:
            def worksheet(self, nome):
                raise ip.gspread.WorksheetNotFound(nome)
        assert ip.carregar_descricoes_solicitacoes_import(_SpreadsheetSemAba()) == {}

    def test_linha_sem_descricao_e_ignorada(self):
        sh = self._spreadsheet_fake([
            ["3419", "1", "100", "5", ""],
        ])
        assert ip.carregar_descricoes_solicitacoes_import(sh) == {}


# --- regra dos 3 fatores para ATENDIDO (2026-10-05) ---------------------------

class TestAtendidoExigeTresFatores:
    MAPA = {
        "PEDIDO": {"origem": "Numero", "tipo": "inteiro"},
        "PRODUTO": {"origem": "Produto", "tipo": "produto"},
        "ENTREGA": {"origem": "Dt. Dig.Nota", "tipo": "data"},
    }
    CAB = ["PEDIDO", "PRODUTO", "ENTREGA", "STATUS"]

    def _rodar(self, linha, confirma):
        df = pd.DataFrame([linha])
        return ip.processar_linhas_import(
            df, self.MAPA, self.CAB, {}, [], ("PEDIDO", "PRODUTO"), {},
            campo_status="STATUS", calcular_status=ip.valor_status_origem_import,
            gatilho_status=ip.STATUS_GATILHO_SUBSTITUICAO_IMPORT,
            confirma_atendido=confirma,
        )

    def test_linha_nova_com_entrega_mas_sem_os_3_fatores_nao_vira_atendido(self):
        linha = {"Numero": 100, "Produto": "5", "Dt. Dig.Nota": pd.Timestamp("2026-09-20"),
                 "Num da Nota": "", "Status Aprov": "Aprovado - Aguardando Entrega",
                 "Dt Lib. PC": pd.Timestamp("2026-09-01")}
        novas, *_ = self._rodar(linha, ip.atendido_confirmado_import)
        assert novas[0][self.CAB.index("STATUS")] == "APROVADO"

    def test_linha_nova_com_os_3_fatores_vira_atendido(self):
        linha = {"Numero": 100, "Produto": "5", "Dt. Dig.Nota": pd.Timestamp("2026-09-20"),
                 "Num da Nota": "000123 - 1", "Status Aprov": "Aprovado - Totalmente Entregue",
                 "Dt Lib. PC": pd.Timestamp("2026-09-01")}
        novas, *_ = self._rodar(linha, ip.atendido_confirmado_import)
        assert novas[0][self.CAB.index("STATUS")] == "ATENDIDO"


class TestVarreduraAtendidoSemNf:
    CAB = ["STATUS", "PEDIDO", "PRODUTO", "ENTREGA", "QTD", "QTD ENTREGUE"]

    def _planilha(self, linhas):
        ws = _FakeWorksheetComDados([self.CAB, *linhas])
        return _FakeSpreadsheetComAbas({"Pedidos": ws}), ws

    def test_atendido_sem_entrega_volta_para_enviado_ao_fornecedor(self):
        sheet, ws = self._planilha([
            ["ATENDIDO", "178996", "0000004756", "", "10", "0"],
            ["ATENDIDO", "178997", "0000004757", "05/09/2026", "10", "10"],
        ])
        assert ip.reverter_atendido_sem_entrega_import(sheet) == ["178996"]
        c = ws.update_cells_chamado
        assert len(c) == 1 and (c[0].row, c[0].col, c[0].value) == (2, 1, "ENVIADO AO FORNECEDOR")

    def test_sem_atendido_indevido_nao_grava_nada(self):
        sheet, ws = self._planilha([["APROVADO", "1", "0000000001", "", "1", "0"]])
        assert ip.reverter_atendido_sem_entrega_import(sheet) == []
        assert ws.update_cells_chamado is None

    def test_varredura_de_entrega_nunca_marca_atendido(self):
        # ENTREGA preenchida + qtd completa: antes virava ATENDIDO sozinho;
        # agora so o import (3 fatores) marca ATENDIDO.
        sheet, ws = self._planilha([["ENVIADO AO FORNECEDOR", "1", "0000000001", "05/09/2026", "10", "10"]])
        assert ip.forcar_atendido_quando_entrega_import(sheet) == 0
        assert ws.update_cells_chamado is None

    def test_varredura_de_entrega_continua_marcando_entrega_parcial(self):
        sheet, ws = self._planilha([["ATENDIDO", "1", "0000000001", "05/09/2026", "10", "4"]])
        assert ip.forcar_atendido_quando_entrega_import(sheet) == 1
        assert ws.update_cells_chamado[0].value == "ENTREGA PARCIAL"


# --- pedidos de usuario "contrato" (2026-10-08) ------------------------------

class TestStatusContratoPorUsuario:
    MAPA = {
        "PEDIDO": {"origem": "Numero", "tipo": "inteiro"},
        "PRODUTO": {"origem": "Produto", "tipo": "produto"},
    }
    CAB = ["PEDIDO", "PRODUTO", "STATUS", "ENVIO"]

    def test_reconhece_usuario_independente_de_caixa_e_pontuacao(self):
        assert ip.status_forcado_por_usuario_import({"Nome Usuario": "BIANCAGEISSLER"}) == "CONTRATO"
        assert ip.status_forcado_por_usuario_import({"Nome Usuario": "biancageissler"}) == "CONTRATO"
        assert ip.status_forcado_por_usuario_import({"Nome Usuario": "BIANCA.GEISSLER"}) == "CONTRATO"
        assert ip.status_forcado_por_usuario_import({"Nome Usuario": "SILVIO.SILVEIRA"}) is None
        assert ip.status_forcado_por_usuario_import({}) is None

    def _rodar(self, linha, indice):
        df = pd.DataFrame([linha])
        return ip.processar_linhas_import(
            df, self.MAPA, self.CAB, {}, [], ("PEDIDO", "PRODUTO"), indice,
            campo_status="STATUS", calcular_status=ip.valor_status_origem_import,
            gatilho_status=ip.STATUS_GATILHO_SUBSTITUICAO_IMPORT,
            status_forcado=ip.status_forcado_por_usuario_import,
        )

    def test_linha_nova_do_usuario_nasce_contrato(self):
        linha = {"Numero": 200, "Produto": "5", "Nome Usuario": "BIANCAGEISSLER", "Status Aprov": "Aprovado - Aguardando Entrega",
                 "Dt Lib. PC": pd.Timestamp("2026-10-01")}
        novas, *_ = self._rodar(linha, {})
        assert novas[0][self.CAB.index("STATUS")] == "CONTRATO"

    def test_linha_existente_atendida_e_enviada_vira_contrato(self):
        indice = {("200", "0000000005"): {"row_num": 7, "valores": {"PEDIDO": "200", "PRODUTO": "0000000005", "STATUS": "ATENDIDO", "ENVIO": "08/10/2026"}}}
        linha = {"Numero": 200, "Produto": "5", "Nome Usuario": "BIANCAGEISSLER", "Status Aprov": "Aprovado - Aguardando Entrega"}
        _, atualizacoes, _, atualizadas, _ = self._rodar(linha, indice)
        assert (7, self.CAB.index("STATUS") + 1, "CONTRATO") in atualizacoes
        assert atualizadas == 1

    def test_nf_completa_prevalece_sobre_o_status_forcado(self):
        """NF (Num da Nota + Dt. Dig.Nota) prevalece sobre CONTRATO (2026-10-28)."""
        nf = {"Num da Nota": "000123 - 1", "Dt. Dig.Nota": pd.Timestamp("2026-10-20")}
        assert ip.status_forcado_por_usuario_import({"Nome Usuario": "BIANCAGEISSLER", **nf}) is None
        linha = {"Numero": 200, "Produto": "5", "Nome Usuario": "BIANCAGEISSLER", "Status Aprov": "Aprovado - Totalmente Entregue", **nf}
        novas, *_ = self._rodar(linha, {})
        assert novas[0][self.CAB.index("STATUS")] == "ATENDIDO"
        indice = {("200", "0000000005"): {"row_num": 7, "valores": {"PEDIDO": "200", "PRODUTO": "0000000005", "STATUS": "CONTRATO"}}}
        _, atualizacoes, *_ = self._rodar(linha, indice)
        assert (7, self.CAB.index("STATUS") + 1, "ATENDIDO") in atualizacoes

    def test_linha_nova_do_aprendiz_nasce_compra_direta(self):
        linha = {"Numero": 300, "Produto": "5", "Nome Usuario": "aprendiz.compras", "Status Aprov": "Aprovado - Aguardando Entrega",
                 "Dt Lib. PC": pd.Timestamp("2026-10-01")}
        novas, *_ = self._rodar(linha, {})
        assert novas[0][self.CAB.index("STATUS")] == "COMPRA DIRETA"

    def test_linha_existente_do_aprendiz_vira_compra_direta(self):
        indice = {("300", "0000000005"): {"row_num": 7, "valores": {"PEDIDO": "300", "PRODUTO": "0000000005", "STATUS": "APROVADO"}}}
        linha = {"Numero": 300, "Produto": "5", "Nome Usuario": "APRENDIZ.COMPRAS", "Status Aprov": "Aprovado - Aguardando Entrega"}
        _, atualizacoes, _, atualizadas, _ = self._rodar(linha, indice)
        assert (7, self.CAB.index("STATUS") + 1, "COMPRA DIRETA") in atualizacoes
        assert atualizadas == 1

    def test_aprendiz_com_entrega_nao_vira_compra_direta(self):
        assert ip.status_forcado_por_usuario_import({"Nome Usuario": "aprendiz.compras", "Dt. Dig.Nota": pd.Timestamp("2026-10-10")}) is None
        assert ip.status_forcado_por_usuario_import({"Nome Usuario": "aprendiz.compras"}) == "COMPRA DIRETA"

    def test_outro_usuario_nao_e_afetado(self):
        linha = {"Numero": 201, "Produto": "6", "Nome Usuario": "DAIANA.LIMA", "Status Aprov": "Pendente (Nível 01)"}
        novas, *_ = self._rodar(linha, {})
        assert novas[0][self.CAB.index("STATUS")] == "PENDENTE DE APROVAÇÃO"

    def test_sincronizacao_de_compra_direta_nao_sobrescreve_contrato(self):
        sol = _FakeWorksheetComDados([["SOLICITAÇÃO", "ITEM SC", "PEDIDO", "STATUS", "CRITICIDADE"], ["140380", "1", "177074", "", "COMPRAS DIRETA"]])
        ped = _FakeWorksheetComDados([["STATUS", "SOLICITAÇÃO", "PEDIDO"], ["CONTRATO", "140380", "177074"]])
        sheet = _FakeSpreadsheetComAbas({"Solicitacoes": sol, "Pedidos": ped})
        assert ip.sincronizar_status_compra_direta_import(sheet) == 0
        assert ped.update_cells_chamado is None


class TestVarreduraEntregaNaoMexeEmContrato:
    def test_contrato_com_entrega_parcial_continua_contrato(self):
        ws = _FakeWorksheetComDados([["STATUS", "PEDIDO", "PRODUTO", "ENTREGA", "QTD", "QTD ENTREGUE"],
                                     ["CONTRATO", "177369", "0000000001", "17/06/2026", "10", "4"]])
        sheet = _FakeSpreadsheetComAbas({"Pedidos": ws})
        assert ip.forcar_atendido_quando_entrega_import(sheet) == 0
        assert ws.update_cells_chamado is None


class TestPendenteNivelCruNaoPrendeOPedido:
    @pytest.mark.parametrize("nivel", ["1", "2", "3", "4", "01", "02", "03"])
    def test_qualquer_nivel_vira_pendente_de_aprovacao(self, nivel):
        linha = {"Status Aprov": f"Pendente (Nível {nivel})", "Dt Lib. PC": ""}
        assert ip.valor_status_origem_import(linha) == "PENDENTE DE APROVAÇÃO"

    @pytest.mark.parametrize("cru", ["PENDENTE (NÍVEL 2)", "S/APROVADOR"])
    def test_status_cru_ja_gravado_pode_ser_recalculado(self, cru):
        assert ip.normalizar_status_import(cru) in ip.STATUS_GATILHO_SUBSTITUICAO_IMPORT

    def test_pedido_preso_em_pendente_nivel_2_vira_aprovado_quando_totvs_aprova(self):
        linha = {"Status Aprov": "Aprovado - Aguardando Entrega", "Dt Lib. PC": "14/10/2026"}
        assert ip.valor_status_origem_import(linha) == "APROVADO"


class TestCotacaoSeisDigitos:
    @pytest.mark.parametrize("bruto,esperado", [
        (21073, "021073"), (21253.0, "021253"), ("21253.0", "021253"),
        ("021073", "021073"), (499, "000499"), ("XXXXXX", "XXXXXX"), ("", ""),
    ])
    def test_formata_cotacao(self, bruto, esperado):
        assert ip.fmt_cotacao_import(bruto) == esperado

    def test_mapa_de_solicitacoes_usa_formatador_de_cotacao(self):
        assert ip.MAPA_SOLICITACOES_IMPORT["COTAÇÃO"]["tipo"] == "cotacao"


class TestGradeStatusSolicitacoes20261027:
    @pytest.mark.parametrize("legenda,esperado", [
        ("Integração Módulo Gestão de Contratos", "CONTRATO"),
        ("Solicitação Bloqueada", "BLOQUEADA"),
        ("Solicitação em Processo de Cotação", "EM COTAÇÃO"),
        ("Solicitação Encerrada na Cotação", "REJEITADA"),
        ("Solicitação Parcialmente Atendida", "PARCIALMENTE ATENDIDO"),
        ("Solicitação Pendente", "AGUARDANDO COTAÇÃO"),
        ("Solicitação Rejeitada", "REJEITADO"),
        ("Solicitação Totalmente Atendida", "ATENDIDO"),
    ])
    def test_legenda_para_status(self, legenda, esperado):
        assert ip.status_da_legenda_import({"Legenda": legenda}) == esperado

    @pytest.mark.parametrize("atual", ["PENDENTE", "ATENDIDA", "PARCIALMENTE ATENDIDA", "AGUARDANDO COTAÇÃO", ""])
    def test_status_antigos_e_automaticos_podem_ser_recalculados(self, atual):
        assert ip.normalizar_status_import(atual) in ip.GATILHO_STATUS_SOLICITACOES_IMPORT

    @pytest.mark.parametrize("manual", ["REJEITADO", "CONTRATO", "REVISAR", "PEDIDO GERADO"])
    def test_status_manuais_continuam_protegidos(self, manual):
        assert ip.normalizar_status_import(manual) not in ip.GATILHO_STATUS_SOLICITACOES_IMPORT


class TestPendenteComAcentoQuebrado:
    @pytest.mark.parametrize("bruto", ["Pendente (N vel 01)", "Pendente (N vel 2)", "Pendente (Nivel 03)", "PENDENTE (NÍVEL 4)"])
    def test_vira_pendente_de_aprovacao(self, bruto):
        assert ip.valor_status_origem_import({"Status Aprov": bruto, "Dt Lib. PC": ""}) == "PENDENTE DE APROVAÇÃO"

    @pytest.mark.parametrize("cru", ["PENDENTE (N VEL 01)", "PENDENTE (N VEL 2)", "PENDENTE (NÍVEL 7)"])
    def test_status_cru_ja_gravado_e_recalculavel(self, cru):
        assert ip.normalizar_status_import(cru) in ip.STATUS_GATILHO_SUBSTITUICAO_IMPORT

    def test_status_manual_continua_fora_do_gatilho(self):
        assert ip.normalizar_status_import("ENVIADO AO FORNECEDOR") not in ip.STATUS_GATILHO_SUBSTITUICAO_IMPORT


class TestArquivoComAbaExtraNaFrente:
    def _arquivo(self, tmp_path, colunas):
        caminho = tmp_path / "mata121.xlsx"
        with pd.ExcelWriter(caminho) as w:
            pd.DataFrame([["Rótulos de Linha", "PLANILHA"]]).to_excel(w, sheet_name="Planilha1", index=False, header=False)
            pd.DataFrame([["Listagem do Browse"] + [""] * (len(colunas) - 1), colunas, ["x"] * len(colunas)]).to_excel(
                w, sheet_name="Listagem do Browse", index=False, header=False)
        return caminho

    def test_reconhece_pc_mesmo_com_planilha1_na_frente(self, tmp_path):
        caminho = self._arquivo(tmp_path, ["Dt. Dig.Nota", "Num da Nota", "Numero", "Produto", "Status Aprov"])
        with open(caminho, "rb") as fh:
            assert ip.detectar_tipo_arquivo_import(io.BytesIO(fh.read())) == "PC"

    def test_formato_antigo_so_com_uma_aba_continua_funcionando(self, tmp_path):
        caminho = tmp_path / "mata110.xlsx"
        pd.DataFrame([["Listagem do Browse", ""], ["Cod SC. SCM", "Numero da SC"], ["SCM1", "1"]]).to_excel(caminho, index=False, header=False)
        with open(caminho, "rb") as fh:
            assert ip.detectar_tipo_arquivo_import(io.BytesIO(fh.read())) == "SC"


class TestColunasDescricaoPorConteudo:
    def _df(self, primeira, segunda):
        return pd.DataFrame({"Descricao": primeira, "Descricao.1": segunda})

    def test_condicao_primeiro_formato_antigo(self):
        df = ip.normalizar_colunas_descricao_pc_import(self._df(["A VISTA", "30 DIAS D"], ["PROTETOR SOLAR 4L", "CALCA PROT M"]))
        assert list(df["Descricao"]) == ["A VISTA", "30 DIAS D"]
        assert list(df["Descricao.1"]) == ["PROTETOR SOLAR 4L", "CALCA PROT M"]

    def test_condicao_depois_formato_de_23_10(self):
        df = ip.normalizar_colunas_descricao_pc_import(self._df(["COTOVELO 90GR PVC 100MM", "SERRA MANUAL 300X13"], ["30/60 DD", "ENT+15"]))
        assert list(df["Descricao"]) == ["30/60 DD", "ENT+15"]
        assert list(df["Descricao.1"]) == ["COTOVELO 90GR PVC 100MM", "SERRA MANUAL 300X13"]

    def test_uma_coluna_so_e_a_do_item(self):
        df = ip.normalizar_colunas_descricao_pc_import(pd.DataFrame({"Descricao": ["LUVA SEG"]}))
        assert list(df["Descricao.1"]) == ["LUVA SEG"] and list(df["Descricao"]) == [""]

    @pytest.mark.parametrize("v", ["A VISTA", "30 DIAS D", "30/60 DD", "A PRAZO", "PAGO", "ENT+30,60,90,120,150", "12D", "30%+30%+40%", "CARTAO CREDITO", "30, 60, 90 DDL", "VENCIDO", "ENTR + 1 PARC", "Á PRAZO 28 DIAS", "6 PARCELAS"])
    def test_reconhece_condicoes_reais(self, v):
        assert ip._parece_condicao_pagamento_import([v]) == 1.0

    @pytest.mark.parametrize("v", ["COTOVELO 90GR PVC BR PTA/BOLS 100MM", "PROTETOR SOLAR FATOR 60FPS BMB 4L", "SERRA MANUAL SEMI-RIG BIMETAL GERAL 300X13X0,6MM 18D"])
    def test_nao_confunde_descricao_de_item(self, v):
        assert ip._parece_condicao_pagamento_import([v]) == 0.0


class TestLiberacaoSoComPedidoAprovado:
    def test_pendente_nivel_2_perde_a_data_e_aprovado_mantem(self):
        df = pd.DataFrame({
            "Status Aprov": ["Pendente (N vel 02)", "Aprovado - Aguardando Entrega", "Aprovado - Totalmente Entregue", "Bloqueado", "Aprovado - Entregue Parcial", "Liberado Direto"],
            "Dt Lib. PC": [pd.Timestamp("2026-11-09")] * 6,
        })
        out = ip.liberacao_so_aprovado_import(df)
        assert out["Dt Lib. PC"].tolist()[0] == ""
        assert out["Dt Lib. PC"].tolist()[3] == ""
        assert out["Dt Lib. PC"].tolist()[1] == pd.Timestamp("2026-11-09")
        assert out["Dt Lib. PC"].tolist()[2] == pd.Timestamp("2026-11-09")
        assert out["Dt Lib. PC"].tolist()[4] == pd.Timestamp("2026-11-09")
        assert out["Dt Lib. PC"].tolist()[5] == ""

    def test_entregue_sem_prefixo_aprovado_tambem_vale(self):
        df = pd.DataFrame({
            "Status Aprov": ["Entregue Parcial", "Totalmente Entregue", "Aguardando Entrega"],
            "Dt Lib. PC": [pd.Timestamp("2026-11-09")] * 3,
        })
        assert ip.liberacao_so_aprovado_import(df)["Dt Lib. PC"].tolist() == [pd.Timestamp("2026-11-09")] * 2 + [""]

    def test_pedido_volta_para_aprovacao_e_ganha_a_nova_data(self):
        """Aprovado em 09/11, volta pra Pendente (Nível 02): a Aprovação PC é
        apagada. Reaprovado em 12/11: entra a data nova."""
        indice = _indice_pedido_existente(
            PEDIDO="100", PRODUTO="0000000005", SOLICITAÇÃO="003419",
            **{"DATA PEDIDO": "01/11/2026", "DATA LIBERAÇÃO": "09/11/2026", "STATUS": "APROVADO"},
        )
        col_lib = CABECALHO_REAL_PEDIDOS.index("DATA LIBERAÇÃO") + 1
        col_st = CABECALHO_REAL_PEDIDOS.index("STATUS") + 1

        pendente = ip.liberacao_so_aprovado_import(_linha_origem_pedido(
            **{"Status Aprov": "Pendente (Nível 02)", "Dt Lib. PC": pd.Timestamp("2026-11-10")}))
        _, atualizacoes, _, _, _ = _rodar_import_pedidos(pendente, indice)
        assert (8, col_st, "PENDENTE DE APROVAÇÃO") in atualizacoes
        assert (8, col_lib, "") in atualizacoes  # voltou pra aprovação: a data sai

        indice[("100", "0000000005")]["valores"]["STATUS"] = "PENDENTE DE APROVAÇÃO"
        indice[("100", "0000000005")]["valores"]["DATA LIBERAÇÃO"] = ""
        reaprovado = ip.liberacao_so_aprovado_import(_linha_origem_pedido(
            **{"Status Aprov": "Aprovado - Aguardando Entrega", "Dt Lib. PC": pd.Timestamp("2026-11-12")}))
        _, atualizacoes, _, _, _ = _rodar_import_pedidos(reaprovado, indice)
        assert (8, col_lib, "12/11/2026") in atualizacoes
        assert (8, col_st, "APROVADO") in atualizacoes

    def test_rejeitado_ou_bloqueado_nao_apaga_a_data(self):
        indice = _indice_pedido_existente(
            PEDIDO="100", PRODUTO="0000000005", SOLICITAÇÃO="003419",
            **{"DATA PEDIDO": "01/11/2026", "DATA LIBERAÇÃO": "09/11/2026", "STATUS": "APROVADO"},
        )
        col_lib = CABECALHO_REAL_PEDIDOS.index("DATA LIBERAÇÃO") + 1
        for st in ("Rejeitado", "Bloqueado"):
            df = ip.liberacao_so_aprovado_import(_linha_origem_pedido(**{"Status Aprov": st}))
            _, atualizacoes, _, _, _ = _rodar_import_pedidos(df, indice)
            assert not any(a[1] == col_lib for a in atualizacoes)


class TestCriticidadeMata110:
    @pytest.mark.parametrize("totvs, base", [
        ("Rotineira", "ROTINEIRA"), ("Emergencial", "EMERGENCIAL"), ("Emergenciais", "EMERGENCIAL"),
        ("Compra Direta", "COMPRA DIRETA"), ("Compras Direta", "COMPRA DIRETA"), ("Correcao", "CORREÇÃO DE PROCESSO"),
        ("Correção de Processo", "CORREÇÃO DE PROCESSO"), ("", ""), (None, ""), ("Outra Coisa", "OUTRA COISA"),
    ])
    def test_vocabulario_da_base(self, totvs, base):
        assert ip.fmt_criticidade_import(totvs) == base

    def test_criticidade_do_totvs_sobrescreve_e_vazio_nao_apaga(self):
        cab = ip.CABECALHO_SOLICITACOES_IMPORT + ["STATUS"]
        atual = {c: "" for c in cab}
        atual.update({"SOLICITAÇÃO": "143284", "ITEM SC": "01", "CRITICIDADE": "ROTINEIRA"})
        indice = {("143284", "01"): {"row_num": 5, "valores": atual}}
        col = cab.index("CRITICIDADE") + 1

        def rodar(crit):
            df = pd.DataFrame([{"Numero da SC": "143284", "Item da SC": "01", "Criticidade": crit}])
            return ip.processar_linhas_import(
                df, ip.MAPA_SOLICITACOES_IMPORT, cab, {}, ip.CAMPOS_MANUAIS_SOLICITACOES_IMPORT,
                ip.CHAVE_SOLICITACOES_IMPORT, indice,
                campos_sempre_sobrescreve=ip.CAMPOS_SEMPRE_SOBRESCREVE_SOLICITACOES_IMPORT,
            )[1]

        assert (5, col, "EMERGENCIAL") in rodar("Emergencial")
        assert not any(a[1] == col for a in rodar(""))


class TestPedidoDaSolicitacaoEspelhaTotvs:
    """2026-12-01: Pedido excluido no Totvs devolve a SC para cotacao; o numero
    antigo na aba Solicitacoes escondia a SC do painel (SC 141738 / PC 181293)."""

    CAB = ip.CABECALHO_SOLICITACOES_IMPORT + ["STATUS"]

    def _rodar(self, pedido_totvs, pedido_atual, mapa=None, com_coluna=True):
        atual = {c: "" for c in self.CAB}
        atual.update({"SOLICITAÇÃO": "141738", "ITEM SC": "0001", "PRODUTO": "0000007927", "PEDIDO": pedido_atual})
        indice = {("141738", "0001"): {"row_num": 9, "valores": atual}}
        linha = {"Numero da SC": "141738", "Item da SC": "0001", "Produto": "0000007927"}
        if com_coluna:
            linha["Num. Pedido"] = pedido_totvs
        return ip.processar_linhas_import(
            pd.DataFrame([linha]), ip.MAPA_SOLICITACOES_IMPORT, self.CAB, {}, ip.CAMPOS_MANUAIS_SOLICITACOES_IMPORT,
            ip.CHAVE_SOLICITACOES_IMPORT, indice,
            mapa_pedidos_por_produto=mapa or {},
            campos_espelho=ip.CAMPOS_ESPELHO_SOLICITACOES_IMPORT,
        )[1]

    @property
    def col(self):
        return self.CAB.index("PEDIDO") + 1

    def test_totvs_sem_pedido_apaga_pedido_antigo(self):
        assert (9, self.col, "") in self._rodar(None, "181293")

    def test_totvs_com_outro_pedido_substitui(self):
        assert (9, self.col, "182400") in self._rodar("182400", "181293")

    def test_fallback_de_pedido_ativo_mantem(self):
        atual = self._rodar(None, "181293", mapa={("141738", "0000007927"): "181293"})
        assert not any(a[1] == self.col for a in atual)

    def test_sem_coluna_no_arquivo_nao_apaga(self):
        assert not any(a[1] == self.col for a in self._rodar(None, "181293", com_coluna=False))

    def test_mapa_ignora_pedido_excluido(self):
        class Ws:
            def get_all_values(self):
                return [["STATUS", "SOLICITAÇÃO", "PRODUTO", "PEDIDO"],
                        ["EXCLUÍDO DO TOTVS", "141738", "0000007927", "181293"],
                        ["APROVADO", "141739", "0000007928", "181300"]]
        class Sh:
            def worksheet(self, _):
                return Ws()
        mapa = ip.carregar_mapa_pedidos_por_produto_import(Sh())
        assert ("141738", "0000007927") not in mapa
        assert mapa[("141739", "0000007928")] == "181300"


class TestNomeUsuarioNosPedidos:
    """Coluna NOME USUARIO (login do Totvs que emitiu o pedido): o painel
    Panorama Executivo atribui o pedido ao comprador por ela (2026-12-04)."""

    CAB = ["PEDIDO", "PRODUTO", "NOME USUARIO"]

    def _mapa(self):
        return {k: ip.MAPA_PEDIDOS_IMPORT[k] for k in self.CAB}

    def _rodar(self, indice):
        df = pd.DataFrame({"Numero": [100], "Produto": ["5"], "Nome Usuario": ["DAIANA.LIMA"]})
        return ip.processar_linhas_import(
            df, self._mapa(), self.CAB, {}, [], ("PEDIDO", "PRODUTO"), indice_existentes=indice,
        )

    def test_linha_nova_grava_o_usuario(self):
        novas, _, _, _, _ = self._rodar({})
        assert novas[0][self.CAB.index("NOME USUARIO")] == "DAIANA.LIMA"

    def test_celula_em_branco_e_preenchida(self):
        indice = {("100", "0000000005"): {"row_num": 7, "valores": {"PEDIDO": "100", "PRODUTO": "0000000005", "NOME USUARIO": ""}}}
        _, atualizacoes, _, atualizadas, _ = self._rodar(indice)
        assert atualizadas == 1

    def test_celula_ja_preenchida_nao_e_sobrescrita(self):
        indice = {("100", "0000000005"): {"row_num": 7, "valores": {"PEDIDO": "100", "PRODUTO": "0000000005", "NOME USUARIO": "EDNILSONBRITO"}}}
        _, atualizacoes, dup, atualizadas, _ = self._rodar(indice)
        assert atualizadas == 0 and dup == 1


class TestUsuariosIgnorados:
    """BIANCAGEISSLER nao existe pro portal: linhas dele sao descartadas do
    arquivo do Totvs antes de gravar (decisao do usuario, 2026-12-04)."""

    def test_remove_so_as_linhas_do_usuario_ignorado(self):
        df = pd.DataFrame({
            "Numero": [1, 2, 3, 4],
            "Nome Usuario": ["BIANCAGEISSLER", "biancageissler ", "DAIANA.LIMA", None],
        })
        assert ip.remover_usuarios_ignorados_import(df)["Numero"].tolist() == [3, 4]

    def test_sem_coluna_nome_usuario_nao_mexe(self):
        df = pd.DataFrame({"Numero": [1, 2]})
        assert len(ip.remover_usuarios_ignorados_import(df)) == 2
