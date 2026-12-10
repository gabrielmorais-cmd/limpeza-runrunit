"""
Limpeza de anexos do Runrun.it — APENAS anexos enviados em 2024.

Fluxo seguro em 3 etapas:
  1) python limpar_anexos_2024.py inspecionar <ID_TAREFA>
       Mostra o JSON cru dos anexos de uma tarefa (confere nomes dos campos).
  2) python limpar_anexos_2024.py inventario
       NÃO apaga nada. Varre as tarefas e gera anexos_2024.csv
       com todos os anexos de 2024 (id, nome, tamanho, data, tarefa).
  3) python limpar_anexos_2024.py apagar
       Lê anexos_2024.csv e apaga SOMENTE os IDs listados lá.
       Pede confirmação digitada. Retoma de onde parou se interromper.

Credenciais (nunca coloque no código):
  Windows (PowerShell):
    $env:RUNRUN_APP_KEY="sua_app_key"
    $env:RUNRUN_USER_TOKEN="seu_user_token"

Requisito: pip install requests
"""

import csv
import json
import os
import sys
import time
from datetime import datetime, timezone, timedelta

import requests

BASE = "https://runrun.it/api/v1.0"
ANO_ALVO = 2024
TZ_BR = timezone(timedelta(hours=-3))  # America/Sao_Paulo

CSV_INVENTARIO = "anexos_2024.csv"
CHECKPOINT_INV = "checkpoint_inventario.json"
LOG_APAGADOS = "apagados.log"

INTERVALO = 0.67  # ~90 req/min (limite da API é 100/min)

APP_KEY = os.environ.get("RUNRUN_APP_KEY")
USER_TOKEN = os.environ.get("RUNRUN_USER_TOKEN")

session = requests.Session()
_ultima_req = 0.0


# ---------------------------------------------------------------- HTTP

def req(method, path, params=None):
    """Requisição com controle de ritmo e tratamento do 429."""
    global _ultima_req
    url = path if path.startswith("http") else BASE + path
    for tentativa in range(6):
        espera = INTERVALO - (time.time() - _ultima_req)
        if espera > 0:
            time.sleep(espera)
        _ultima_req = time.time()
        try:
            r = session.request(method, url, params=params, timeout=60, headers={
                "App-Key": APP_KEY,
                "User-Token": USER_TOKEN,
                "Content-Type": "application/json",
            })
        except requests.RequestException as e:
            print(f"  ! erro de rede ({e}), tentando de novo em 15s")
            time.sleep(15)
            continue
        if r.status_code == 429:
            print("  ! limite de requisições atingido, pausando 65s...")
            time.sleep(65)
            continue
        if r.status_code >= 500:
            print(f"  ! erro {r.status_code} no servidor, tentando de novo em 20s")
            time.sleep(20)
            continue
        return r
    raise RuntimeError(f"Falhou após várias tentativas: {method} {url}")


def proxima_pagina(r):
    link = r.links.get("next")
    return link["url"] if link else None


# ---------------------------------------------------------------- utilidades

def parse_data(valor):
    if not valor:
        return None
    try:
        return datetime.fromisoformat(str(valor).replace("Z", "+00:00")).astimezone(TZ_BR)
    except ValueError:
        return None


def data_do_anexo(doc):
    for campo in ("uploaded_at", "created_at", "attached_at"):
        d = parse_data(doc.get(campo))
        if d:
            return d
    return None


def tamanho_do_anexo(doc):
    for campo in ("data_file_size", "file_size", "size"):
        if doc.get(campo) is not None:
            try:
                return int(doc[campo])
            except (TypeError, ValueError):
                pass
    return 0


def nome_do_anexo(doc):
    return doc.get("data_file_name") or doc.get("file_name") or doc.get("name") or ""


def fmt_bytes(n):
    for unidade in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unidade}"
        n /= 1024
    return f"{n:.1f} TB"


def checar_credenciais():
    if not APP_KEY or not USER_TOKEN:
        sys.exit("Defina RUNRUN_APP_KEY e RUNRUN_USER_TOKEN nas variáveis de ambiente.")
    r = req("GET", "/users", params={"limit": 1})
    if r.status_code == 401:
        sys.exit("401: App-Key ou User-Token inválidos.")


# ---------------------------------------------------------------- etapa 1

def inspecionar(task_id):
    checar_credenciais()
    r = req("GET", f"/tasks/{task_id}/documents")
    print(f"HTTP {r.status_code}")
    try:
        print(json.dumps(r.json(), indent=2, ensure_ascii=False)[:4000])
    except ValueError:
        print(r.text[:2000])


# ---------------------------------------------------------------- etapa 2

def iterar_tarefas():
    """Percorre tarefas abertas e fechadas, sem repetir."""
    vistos = set()
    for fechada in ("false", "true"):
        pagina = 1
        while True:
            r = req("GET", "/tasks",
                    params={"is_closed": fechada, "limit": 100, "page": pagina})
            if r.status_code != 200:
                print(f"  ! erro {r.status_code} ao listar tarefas (página {pagina})")
                break
            lote = r.json()
            novos = 0
            for t in lote:
                if t.get("id") not in vistos:
                    vistos.add(t.get("id"))
                    novos += 1
                    yield t
            # fim: página vazia, incompleta ou só repetidas
            if len(lote) < 100 or novos == 0:
                break
            pagina += 1


def inventario():
    checar_credenciais()
    corte = datetime(ANO_ALVO + 1, 1, 1, tzinfo=TZ_BR)

    estado = {"tarefas_feitas": []}
    if os.path.exists(CHECKPOINT_INV):
        with open(CHECKPOINT_INV, encoding="utf-8") as f:
            estado = json.load(f)
        print(f"Retomando: {len(estado['tarefas_feitas'])} tarefas já verificadas.")
    feitas = set(estado["tarefas_feitas"])

    novo_csv = not os.path.exists(CSV_INVENTARIO)
    arq = open(CSV_INVENTARIO, "a", newline="", encoding="utf-8-sig")
    w = csv.writer(arq, delimiter=";")
    if novo_csv:
        w.writerow(["doc_id", "nome", "tamanho_bytes", "tamanho", "anexado_em",
                    "tarefa_id", "tarefa_titulo"])

    total_docs, total_bytes, n = 0, 0, 0
    try:
        for t in iterar_tarefas():
            tid = t.get("id")
            if tid in feitas:
                continue
            n += 1

            # Anexo de 2024 só pode estar em tarefa criada até 31/12/2024
            criada = parse_data(t.get("created_at"))
            qtd = t.get("attachments_count")
            pular = (criada and criada >= corte) or qtd == 0

            if not pular:
                r = req("GET", f"/tasks/{tid}/documents")
                if r.status_code == 200:
                    for doc in r.json():
                        # só arquivos enviados (ignora links do Drive etc.)
                        if doc.get("type", "UploadedDocument") != "UploadedDocument":
                            continue
                        d = data_do_anexo(doc)
                        if d and d.year == ANO_ALVO:
                            tam = tamanho_do_anexo(doc)
                            w.writerow([doc.get("id"), nome_do_anexo(doc), tam,
                                        fmt_bytes(tam), d.isoformat(),
                                        tid, t.get("title", "")])
                            total_docs += 1
                            total_bytes += tam
                else:
                    print(f"  ! tarefa {tid}: HTTP {r.status_code}")

            feitas.add(tid)
            if n % 50 == 0:
                arq.flush()
                with open(CHECKPOINT_INV, "w", encoding="utf-8") as f:
                    json.dump({"tarefas_feitas": list(feitas)}, f)
                print(f"  {len(feitas)} tarefas verificadas | "
                      f"{total_docs} anexos de {ANO_ALVO} nesta execução "
                      f"({fmt_bytes(total_bytes)})")
    finally:
        arq.close()
        with open(CHECKPOINT_INV, "w", encoding="utf-8") as f:
            json.dump({"tarefas_feitas": list(feitas)}, f)

    print(f"\nInventário concluído: {total_docs} anexos de {ANO_ALVO} "
          f"({fmt_bytes(total_bytes)}) nesta execução.")
    print(f"Revise {CSV_INVENTARIO} antes de rodar 'apagar'.")


# ---------------------------------------------------------------- etapa 3

def apagar(limite=None):
    checar_credenciais()
    if not os.path.exists(CSV_INVENTARIO):
        sys.exit("Rode primeiro: python limpar_anexos_2024.py inventario")

    with open(CSV_INVENTARIO, encoding="utf-8-sig") as f:
        linhas = list(csv.DictReader(f, delimiter=";"))

    # Trava de segurança: só aceita anexos datados de 2024
    alvo = [l for l in linhas if l["anexado_em"].startswith(str(ANO_ALVO))]

    ja_apagados = set()
    if os.path.exists(LOG_APAGADOS):
        with open(LOG_APAGADOS, encoding="utf-8") as f:
            ja_apagados = {l.split(";")[0] for l in f if l.strip()}

    pendentes = [l for l in alvo if l["doc_id"] not in ja_apagados]
    total_bytes = sum(int(l["tamanho_bytes"] or 0) for l in pendentes)
    # maiores primeiro: libera mais espaço logo no início
    pendentes.sort(key=lambda l: int(l["tamanho_bytes"] or 0), reverse=True)
    if limite:
        pendentes = pendentes[:limite]
        total_bytes = sum(int(l["tamanho_bytes"] or 0) for l in pendentes)
        print(f"MODO TESTE: só os {len(pendentes)} maiores.")
        for l in pendentes:
            print(f"  - {l['nome']} ({l['tamanho']}) | tarefa {l['tarefa_id']}")

    print(f"{len(pendentes)} anexos de {ANO_ALVO} a apagar ({fmt_bytes(total_bytes)}).")
    print(f"Tempo estimado: ~{len(pendentes) * INTERVALO / 3600:.1f} h")
    if input(f"Digite APAGAR {ANO_ALVO} para confirmar: ").strip() != f"APAGAR {ANO_ALVO}":
        sys.exit("Cancelado.")

    ok = falhas = 0
    with open(LOG_APAGADOS, "a", encoding="utf-8") as log:
        for i, l in enumerate(pendentes, 1):
            r = req("DELETE", f"/documents/{l['doc_id']}")
            if r.status_code in (200, 204, 404):  # 404 = já não existe
                log.write(f"{l['doc_id']};{l['nome']};{datetime.now(TZ_BR).isoformat()}\n")
                log.flush()
                ok += 1
            else:
                falhas += 1
                print(f"  ! {l['doc_id']} ({l['nome']}): HTTP {r.status_code} {r.text[:150]}")
            if i % 100 == 0:
                print(f"  {i}/{len(pendentes)} processados | {ok} apagados | {falhas} falhas")

    print(f"\nFim: {ok} apagados, {falhas} falhas. Log em {LOG_APAGADOS}.")


# ---------------------------------------------------------------- main

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "inspecionar" and len(sys.argv) > 2:
        inspecionar(sys.argv[2])
    elif cmd == "inventario":
        inventario()
    elif cmd == "apagar":
        apagar(int(sys.argv[2]) if len(sys.argv) > 2 else None)
    else:
        print(__doc__)
