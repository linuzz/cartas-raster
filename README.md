# Catálogo não oficial das cartas raster da DHN para o OpenCPN

Catalogação não oficial das cartas raster da DHN para o plugin **Chart Downloader**
(`chartdldr_pi`) do OpenCPN. É um projeto amador, feito por uma pessoa, sem vínculo
com a Marinha do Brasil nem com a Diretoria de Hidrografia e Navegação. O catálogo
é apenas para uso acadêmico.

O pipeline, toda semana:

1. lê o índice oficial no GeoNetwork do IDEM-DHN; se esse índice estiver lento, fora do ar ou devolver um JSON inválido, segue com `data/raster_page.json`, `data/catalogue_pdf.json` e o manifesto/cache já gravados;
2. confere o ZIP de cada carta em `assets.marinha.mil.br`;
3. compara edição, tamanho e SHA-256 com o `data/manifest.json`;
4. publica o que mudou — direto, no modo `auto`, ou um pull request por carta, no modo `review`;
5. regenera o catálogo `RncProductCatalog` servido pelo GitHub Pages.

Os binários das cartas **não entram no Git** (limite de 100 MB por arquivo). Cada carta vira um ZIP na Release `cartas` (limite de 2 GB por asset).

## Aviso legal

Este é um projeto amador, feito por uma pessoa, e não oficial. Não há vínculo com a Marinha do Brasil nem com a DHN.

Não há garantia de nenhum tipo. O catálogo é apenas para uso acadêmico. Não se destina a uso comercial e não serve para navegar no lugar das cartas oficiais. As cartas oficiais são as publicadas pela DHN, conforme a NORMAM-511/DHN. A fonte oficial é o site da DHN: <https://www.marinha.mil.br/chm>.

O código está sob a licença MIT; as cartas, os metadados da DHN e o certificado empacotado não estão cobertos por essa licença. Veja [LICENSE](LICENSE).

Os arquivos GeoTIFF oficiais não entram neste catálogo. Se a DHN pedir a retirada de algum conteúdo, ele sai do catálogo.

A carta raster não dispensa a carta de papel atualizada até o último Aviso aos Navegantes.

## O que você precisa configurar no GitHub

O código já pede as permissões nos workflows. Estas opções do repositório precisam ser ligadas à mão, senão o Actions não consegue gravar o manifesto, abrir PR ou publicar o Pages:

1. **Settings → Actions → General → Workflow permissions**
   Escolha **Read and write permissions** e salve.
   Sem isso o `GITHUB_TOKEN` não faz commit nem envia a Release.

2. **Settings → Actions → General**
   Marque **Allow GitHub Actions to create and approve pull requests**.
   Sem isso o modo `review` não abre os PRs.

3. **Settings → Pages → Build and deployment → Source**
   Escolha **GitHub Actions** e salve.
   O catálogo passa a existir em
   `https://linuzz.github.io/cartas-raster/BR_RNCProdCat.xml`
   depois da primeira execução que publica o Pages (modo `auto`, o merge de um PR no modo `review`, ou o workflow **Publicar página do catálogo**).

   Esse workflow só relê `data/manifest.json` e regenera `docs/index.html` e `docs/BR_RNCProdCat.xml`. Não consulta a DHN, não baixa ZIP, não mexe na Release e não apaga assets. Roda manualmente, ou quando muda `docs/` ou o gerador da página. Usa o mesmo grupo de concorrência do deploy da atualização, para os dois não publicarem ao mesmo tempo.

4. **Settings → Secrets and variables → Actions → Variables**
   Crie a variável de repositório **`UPDATE_MODE`** com o valor `auto` ou `review`.
   Se a variável não existir, o agendamento semanal usa `review`.

5. Se `main` tiver **branch protection** com revisão obrigatória, o GitHub Actions precisa de permissão para enviar commits em `main` (bypass da proteção para o Actions, ou um fluxo em que só o modo `review` é usado). No modo `auto` o workflow grava o manifesto direto em `main`.

Opcional, na mesma tela de variáveis:

| Variável | Padrão | Efeito |
| --- | --- | --- |
| `UPDATE_MODE` | `review` | `auto` publica sozinho. `review` abre um PR por carta. |
| `MAX_REVIEW_PRS` | `30` | Quantos PRs novos o modo `review` abre por execução. O resto fica para a semana seguinte. |
| `MIN_RESOLVED_RATIO` | `0.70` | Se menos do que esta fração das cartas tiver ZIP, o workflow **falha e não publica**. Serve para não esvaziar o catálogo quando o site da DHN muda de formato. |

Para rodar na hora: **Actions → Atualizar cartas raster → Run workflow**. O campo do modo, se preenchido, vale só para aquela execução e ignora a variável. A opção de simulação baixa e compara, mas não envia Release nem abre PR.

## Modos

### `auto`

Mudança de conteúdo vira upload na Release `cartas` e atualização do `data/manifest.json` e do catálogo. Não há passo humano.

Uma edição que já foi rejeitada no modo `review` (está em `data/rejected.json`) continua de fora até o arquivo na DHN mudar, mesmo depois de voltar para `auto`. Apague a entrada correspondente em `rejected.json` se quiser publicar essa edição mesmo assim.

O manifesto é gravado em `main` a cada 20 cartas enviadas. Se a execução cair no meio, o que já foi para a Release permanece. A execução seguinte não envia de novo um asset cujo SHA-256 na Release (`digest`) já é o do manifesto. O mesmo tamanho com outro conteúdo é enviado outra vez. Se o digest divergir, o workflow baixa de novo o ZIP da DHN, confere o SHA-256 do manifesto e envia o asset outra vez.

### `review`

Cada carta nova ou com arquivo diferente abre **um pull request**. O PR não altera o manifesto compartilhado (dois PRs não conflitam): ele adiciona `proposals/<número>.json`. A descrição traz número, título, edição anterior e nova, tamanho, URL de origem na DHN e o trecho `<chart>` que entrará no catálogo.

- **Mesclar** o PR publica aquela carta. O workflow baixa o ZIP de novo, confere o SHA-256 aprovado, envia o asset e só então atualiza o manifesto e o catálogo.
- **Fechar** o PR sem mesclar rejeita aquela edição. Ela não é proposta outra vez até aparecer um arquivo novo.
- Um PR marcado com `superseded` foi trocado por uma edição mais nova e **não** conta como rejeição.

Enquanto já existe um PR aberto para a mesma carta e o mesmo SHA-256, outro não é aberto.

## Usar no OpenCPN

1. Instale o OpenCPN com o plugin Chart Downloader (vem com o programa).
2. Abra **Options** (Opções) → **Charts** (Cartas) → aba **Chart Downloader**.
3. Clique em **Add**.
4. Nome: `Cartas Raster DHN (Brasil)`.
5. URL do catálogo:

   `https://linuzz.github.io/cartas-raster/BR_RNCProdCat.xml`

6. Confirme, selecione o catálogo e clique em **Update** para baixar o XML.
7. Marque as cartas e clique em **Download**.
8. Em **Charts** → pastas de cartas, inclua a pasta onde o plugin gravou os ZIP descompactados e reconstrua o banco de cartas.

O catálogo é o formato NOAA `RncProductCatalog` que o plugin já entende (`number`, `title`, `zipfile_location`, `zipfile_datetime_iso8601`, `zipfile_size`, edições). Não é um esquema inventado. A URL dentro de `zipfile_location` aponta para o asset da Release deste repositório.

## De onde vêm as cartas

Conferido no site oficial:

- **Índice:** `https://idem.marinha.mil.br/geonetwork/` — busca JSON `srv/por/q` por “Carta Nautica Raster”. Em novembro de 2026 o índice anunciava 530 conjuntos, com formato `KAP/BSB` e link “Download da Carta Náutica - Raster”. A consulta ao IDEM usa timeout de leitura de 25 s e 2 tentativas, só nesse host. Timeout, falha de conexão, HTTP 4xx/5xx ou JSON/payload inválido geram um `AVISO` e a descoberta continua com as fontes locais: números e ZIP em `data/raster_page.json`, títulos e escalas em `data/catalogue_pdf.json` e metadados já publicados em `data/manifest.json` / `data/variant_cache.json`. Esse fallback não aposenta carta nem apaga asset. Título, escala, UUID e `changeDate` publicados permanecem os do manifesto; carta ainda não publicada usa o título da página, a escala do PDF e, depois do download, o nome do cabeçalho BSB. O health-check, a allowlist, o TLS, o jitter e o disjuntor de `assets.marinha.mil.br` não mudam: se esse host de arquivos falhar, a execução para sem publicar.
- **Arquivo:** `https://assets.marinha.mil.br/chm/sites/www.marinha.mil.br.chm/files/raster/<arquivo>.zip` (o endereço em `www.marinha.mil.br` redireciona para esse host). O ZIP já contém `.BSB` e `.KAP`. A edição usada no catálogo é a do cabeçalho BSB (`CED` / `NTM`), não só a data do metadado.
- **Nome do arquivo:** a DHN pode deixar várias gerações no ar ao mesmo tempo: `<número>.zip`, `<número>_0.zip`, `<número>_1.zip`, e por aí vai. Na rotina semanal o pipeline consulta o nome exato de `data/raster_page.json` e os nomes já validados em `data/manifest.json` e `data/variant_cache.json`, e no máximo o sufixo seguinte `_k+1`. Se esse `arquivo_zip` não tem sufixo numérico, responde HTTP 404 e a carta ainda não tem nome no manifesto nem no cache de variantes, o resolvedor tenta também `<base>_0.zip`, `<base>_1.zip` e `<base>_2.zip`, sem parar no primeiro 404. Quando o arquivo da página responde 200 ou 304, essas tentativas não acontecem. Fora desse caso, a rotina não percorre `_0`, `_1`, `_2`… às cegas. Cartas em que a página ainda diz `<n>.zip` e o arquivo já conferido é `<n>_0.zip` continuam com os dois nomes. `VARIANT_SCAN=full` (ou `monthly`, na primeira segunda-feira do mês no horário de Brasília) volta a varrer a sequência. A edição escolhida é a mais nova do cabeçalho BSB (`CED/SE`, depois a data `ED`, depois o ano do Aviso `NTM` e só então o número). `12.2019` e `2019-12` são o mesmo aviso; `3.2020` é mais novo que `12.2019`. A data do arquivo só desempata. Uma edição mais antiga nunca substitui a que já está publicada. Metadado e SHA das variantes já conferidas ficam em `data/variant_cache.json`. Se o `HEAD` manda `If-None-Match` / `If-Modified-Since` e a resposta é `304`, o tamanho gravado é reaproveitado — o nginx da DHN não manda `Content-Length` no `304`.
- **Página da DHN:** `data/raster_page.json` é a extração estruturada da lista oficial (não é o PDF). O campo `arquivo_zip` é o destino real do hyperlink na página da DHN, não só o texto visível. Ele traz o ZIP de cada carta, inclusive sufixos fora do padrão (`221_9.zip`, `4011_.zip`), nomes com letra minúscula (`4026a.zip`) e as folhas do Solimões (`hsb2.zip`, reconciliadas com o id `4150-HS-B2`) e do Tietê (`ba-1.zip`). Plantas `*PL` sem ZIP próprio não são consultadas. `25122geotiff.zip` não entra no catálogo: a página só publica GeoTIFF, e o OpenCPN RNC precisa de BSB/KAP. Quando chegar um PDF mais novo, regenere só esse JSON (mesmas colunas: `secao`, `numero`, `titulo`, `arquivo_zip`, `tamanho`, `data_arquivo`, `aviso`, `status`, `geotiff`), gravando em `arquivo_zip` o destino real de cada hyperlink, e não commite o PDF.
- **Resposta instável:** HTTP 429 ou 5xx, e falha de rede, são erro temporário. O cliente espera (`Retry-After`, no máximo 60 s, com jitter) e tenta de novo. HTTP 403 não é repetido (uma tentativa) e entra na contagem do disjuntor; a carta não é marcada como ausente. Há um `HEAD` de health-check antes da varredura, num `.zip` de `data/raster_page.json` ou do manifesto (fallback `1011.zip`). A pasta `/files/raster/` não é consultada: esse endereço redireciona para `www.marinha.mil.br` e a allowlist recusa o redirect. HTTP 200, 304 ou 404 no próprio `assets.marinha.mil.br` liberam a varredura; falha de conexão, timeout, 403, 429, 5xx ou redirect recusado param sem publicar. Depois de 5 falhas consecutivas de conexão ou HTTP transitório (`DHN_CIRCUIT_THRESHOLD`), a execução para com erro de indisponibilidade e não publica. O intervalo entre pedidos é aleatório, por padrão entre 1,2 s e 2,0 s (`DHN_MIN_INTERVAL`, `DHN_MAX_INTERVAL`); `429` e `503` aumentam esse intervalo por um tempo. A conexão TLS é reaproveitada (`urllib3`). Se o erro continuar numa carta só, ela entra em `data/unresolved.json` como `erro temporário` e a versão já publicada permanece.
- **Catálogo em papel:** o PDF da DHN só compara anos e, quando a leitura desta execução dá certo, aponta números que não estão no índice do GeoNetwork. Esses números são procurados com o mesmo `HEAD` das outras cartas (nome da página ou do cache e, se ninguém os conhece, `<n>.zip` e `<n>_0.zip`). Se houver ZIP, a carta entra no catálogo com o título do BSB (`CHT/NA`) ou, na falta dele, o título do PDF. O link continua sendo o da Release, nunca o da DHN. Sem ZIP, a carta vai para `data/unresolved.json` como `no catálogo em papel, sem ZIP raster` e isso não é erro. Se o PDF falhar ou estourar os 120 s do `pdftotext`, essa busca é pulada e nenhuma carta é acrescentada nem removida.
- **Avisos que não removem carta:** carta publicada que sumiu do índice da DHN (possível cancelamento) e número `CHT/NU` do BSB diferente do identificador. Os dois aparecem no resumo do job; o catálogo não muda por causa deles. Sumir só do PDF também não remove carta.
- **Cartas excluídas:** `data/excluded_charts.json` lista números que a DHN substituiu ou cancelou, com o motivo e a carta nova. O pipeline ignora esses números no índice, no catálogo em papel e no manifesto que já estava gravado. Eles não entram no XML, não vão para `unresolved.json` e não geram aviso de possível cancelamento. Na execução seguinte, o job `cleanup-assets` apaga o ZIP correspondente da Release.
- **Retirada de carta duplicada:** o XML do catálogo é regravado antes de apagar o asset. No GitHub Actions a exclusão só roda depois que o Pages publicou esse XML.
- **Agendamento:** o cron é semanal, segunda-feira às 21:15 no horário de Brasília (America/Sao_Paulo, UTC-3). O GitHub Actions só aceita UTC, então a expressão é `15 0 * * 2` (terça-feira 00:15 UTC). O minuto 15 evita a fila da hora cheia. Uma execução que termina bem grava `data/last_checked.txt`. Se o passo de atualização falha, esse arquivo não é commitado e o GitHub Pages fica como estava. O GitHub desliga agendamentos depois de 60 dias sem atividade no repositório.
- **Páginas HTML do CHM** (`www.marinha.mil.br/chm/dados-do-segnav-cartas-raster/...`) ficam atrás de um desafio do Cloudflare a partir de redes de datacenter. O workflow não depende delas: confirma o ZIP com `HEAD`. Se a página estiver acessível, o link do arquivo tem prioridade.
- O certificado de `*.marinha.mil.br` não envia o intermediário (AC Defesa / GlobalSign). O cliente TLS inclui esse intermediário e continua verificando a cadeia até a raiz pública. O certificado intermediário empacotado vale até agosto de 2029.

Se o JSON do índice do IDEM mudar, a paginação repetir ou o total cair abaixo de 400 cartas, a execução avisa e segue com as fontes locais, em vez de abortar. Se a maior parte dos ZIPs sumir em `assets.marinha.mil.br`, o comando termina com erro de layout e **não publica**. Se `assets.marinha.mil.br` não responder (health-check ou disjuntor), o erro é de indisponibilidade — também sem publicar, e sem tratar as cartas como retiradas. Carta sem ZIP entra em `data/unresolved.json` e o restante segue, desde que a fração encontrada fique acima de `MIN_RESOLVED_RATIO`.

Para forçar o nome do ZIP de uma carta sem alterar código, edite `data/source_overrides.json`:

```json
{
  "version": 1,
  "zip_names": {
    "4342A": "4342A.zip"
  }
}
```

A chave é o identificador da carta (`3332`, `1831PL`, `4342A`, `4150-HS-C6`).

## Desenvolvimento

Requer Python 3.11+.

```bash
python -m pip install -e ".[dev]"
python -m pytest
python -m cartas_raster.cli check-catalog docs/BR_RNCProdCat.xml
```

O teste do catálogo reproduz as regras de `chartcatalog.cpp` do OpenCPN: raiz `RncProductCatalog`, elemento `<chart>`, datas que `wxDateTime::ParseDate` / `ParseFormat("%Y%m%d_%H%M%S")` aceitam, e `zipfile_datetime_iso8601` separado por `T` e `Z`, como faz o `wxStringTokenizer` do plugin.

Simular uma atualização sem publicar (ainda assim consulta a DHN):

```bash
python -m cartas_raster.cli run --mode review --dry-run
```
