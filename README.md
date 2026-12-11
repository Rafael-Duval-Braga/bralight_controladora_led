## Arquitetura AP Web + Art-Net (`feat/ap-web-artnet`)

A arquitetura substitui o broker MQTT local por uma rede autônoma em **Wi-Fi SoftAP (`802.11`)** com **HTTP/1.1 assíncrono (`uasyncio`)** no frontend e **UDP broadcast na porta `6454`** (protocolo **Art-Net**: pacotes `ArtDmx` completos, com cabeçalho de 18 bytes seguido dos slots DMX) entre duas placas rodando **MicroPython**:

- **ESP32 padrão — Nó mestre / Access Point (`src/ap/main.py`, `src/ap/index.html`, `src/ap/site.js`):**
  - **Rede local autônoma:** atua como Access Point (`SSID: Bralight_AP`, senha `bralight123`, canal `6`, até `4` clientes simultâneos, IP `192.168.4.1`), eliminando dependência de roteador externo, internet ou broker MQTT.
  - **Servidor HTTP assíncrono (`uasyncio`):** escuta na porta `80` e entrega os arquivos estáticos (`/` → `index.html` e `/site.js`) lidos em blocos a partir da *flash* para reduzir o consumo de RAM.
  - **API HTTP de controle e estado:**
    - `GET /state`: retorna o estado atual (`r`, `g`, `b`, `d` de `0` a `255`, `f` ventoinha `0/1`, `demo` `0/1`) na inicialização da página.
    - `GET /set?r=...&g=...&b=...&d=...&f=...&demo=...`: atualiza os valores em memória e responde `204 No Content`. Todos os parâmetros são opcionais.
  - **Interface web (`<canvas>`):** renderiza uma roda de cores em brilho máximo (`r`, `g`, `b`) com cache de *canvas* para manter fluidez ao toque e controle independente de intensidade (`d`), aplicando *throttle* de ~`15 Hz` nas requisições `/set` e controle de concorrência para não empilhar chamadas HTTP.
  - **Controles rápidos:** botões de cor pura (R, G, B e Branco), botão **Ventoinha** (liga/desliga a ventoinha no GPIO21 do C3), botão **Demo** e botão **Desligar tudo** (zera a intensidade, desliga a ventoinha e o demo, mantendo a cor salva). Mexer na roda, no dimmer ou num botão de cor encerra o demo.
  - **Modo demo:** executado no AP, que gera os quadros a ~`40 Hz`. Sequência em laço: *fade* de R → G → B → Branco; *flash* de cada um em intensidade máxima; *fade* de R+G → G+B → R+B; *flash* de cada combinação; e transição suave por uma paleta de 16 cores (incluindo as 7 anteriores).
  - **Transmissão Art-Net (~`10 Hz`, ~`40 Hz` no demo):** tarefa assíncrona dedicada envia `ArtDmx` em *broadcast* para `192.168.4.255:6454`, garantindo atualização periódica mesmo sem novos toques na interface. Slots a partir do endereço DMX:

    | Slot | Conteúdo |
    |---|---|
    | 1–3 | R, G, B (cor base em brilho máximo) |
    | 4 | Intensidade (`d`) |
    | 5 | Ventoinha (`0` ou `255`) |
    | 6 | Sem *fade* (`255` nos *flashes* do demo, senão `0`) |

  - **Watchdog:** o `WDT` só é alimentado enquanto a tarefa Art-Net estiver enviando; se ela parar, a placa reinicia.
  - **Persistência em *flash*:** salva o último estado (cor, intensidade e ventoinha; o demo sempre volta desligado) em `rgb_state.json` após ~`2 s` sem alterações (evitando escritas excessivas durante o arraste contínuo da roda/dimmer) e restaura os valores no *boot*.

- **ESP32-C3 SuperMini — Nó escravo / Receptor & Dimmer (`src/c3/main.py`):**
  - **Conexão e recepção UDP:** conecta-se ao Wi-Fi `Bralight_AP` e escuta pacotes UDP na porta `6454`, interpretando os slots `r`, `g`, `b`, `d` como cor e intensidade global, e os slots opcionais de ventoinha e "sem *fade*". Pacotes antigos de 4 slots continuam aceitos (ventoinha desligada).
  - **Processamento e acionamento PWM:** aplica correção *gamma* (para linearizar a percepção luminosa), escala pela intensidade `d`, executa *fade* suave entre estados e aciona as saídas PWM da luminária.
  - **Ventoinha (GPIO21):** saída digital, iniciada desligada no *boot*. Acione a ventoinha **sempre por MOSFET/transistor com diodo de roda-livre**, nunca direto no pino. O GPIO21 é o `U0TXD`, então o log da ROM pode pulsar o pino no *reset*; um *pull-down* no *gate* reduz isso a um pulso curto.
  - **Resiliência:** lida com reconexão Wi-Fi, perda de sinal/timeout de pacotes e supervisão por *watchdog* (`WDT`) quando habilitado.

### Fluxo de comunicação

```text
[Celular / PC no Bralight_AP]
       │  HTTP GET /state  |  HTTP GET /set?r=&g=&b=&d=&f=&demo= (~15 Hz)
       ▼
[ESP32 Padrão - 192.168.4.1:80]
       │  Salva rgb_state.json (~2 s após mudança)
       │  ArtDmx [r, g, b, d, ventoinha, sem_fade] -> 192.168.4.255:6454 (~10 Hz / ~40 Hz no demo)
       ▼
[ESP32-C3 SuperMini - Porta UDP 6454]
       │  Gamma + Intensidade (d) + Fade suave
       ▼
[Saídas PWM / Luminária RGB]  +  [GPIO21 / Ventoinha]

