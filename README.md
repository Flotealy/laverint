# Laverie INT

Application web FastAPI qui affiche **en direct et d'un seul coup d'oeil** l'etat
des machines de toutes les laveries (U3, U4, U5, U6, U7), via la librairie
[`laverint`](https://github.com/INT-Scripts/int-libraries/tree/main/packages/laverint).

## Lancer

```bash
uv sync
uv run uvicorn app.main:app --reload
```

Puis <http://127.0.0.1:8000>. Pour tester depuis un telephone sur le meme reseau :

```bash
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## Ce que fait l'application

- **Vue unifiee** : les 5 batiments sur une seule page, avec le nombre de machines
  libres par laverie et un total global.
- **Rendu serveur** : toutes les chaines affichees sont produites en Python. Le
  navigateur recoit du HTML fini et ne met jamais en forme une duree, un prix ou
  un compteur. Voir [Formulation](#formulation--identique-a-celle-de-la-lib).
- **Temps reel** : le serveur pousse les fragments HTML re-rendus par
  Server-Sent Events (`/api/stream`) des qu'un batiment est rafraichi, plus un
  re-rendu periodique (`TICK_INTERVAL = 20 s`) pour que « depuis 14 min » avance
  entre deux balayages (un par minute). `Machine.elapsed` se recalcule a chaque acces : un
  re-rendu suffit, sans requete supplementaire vers l'API.
- **Filtres cote serveur** : onglets par batiment et bascule « Libres », qui sont
  de vrais liens (`?building=U4&free=1`) - equivalents web des flags `--all` /
  `--free` du CLI. Ils fonctionnent **sans JavaScript** ; le script se contente
  d'eviter le rechargement complet.
- **Interface telephone** : mise en page « mobile first », onglets defilables,
  cibles tactiles >= 44 px, prise en compte des encoches (`safe-area-inset`),
  manifeste PWA installable sur l'ecran d'accueil.

## Formulation : identique a celle de la lib

`laverint` fait autorite sur la maniere de dire les choses. [`app/render.py`](app/render.py)
reprend les regles de son CLI a l'identique, pour que `laverint U3` et la page ne
formulent jamais un meme etat differemment :

| Element | `laverint.cli` | Reutilise par |
| :--- | :--- | :--- |
| Duree ecoulee | `_format_elapsed` -> `14 min`, `1h04` | `render.format_elapsed` |
| Etat machine | `_print_machine` -> `libre`, `occupee (depuis 14 min)` | `render.machine_detail` |
| Titre laverie | `_print_building` -> `U3 - 2/3 machine(s) libre(s)` | `render.building_headline` |
| Filtre disponibles | flag `--free` | `render.select` / `?free=1` |

La parite est verifiable en comparant directement avec les fonctions privees de
la librairie, sur les cas limites (`59 min`, `1h00`, `1h04`, `23h59`) :

```
U3-4       '59 min'      '59 min'      OK
U3-5       '1h00'        '1h00'        OK
U3-6       '1h04'        '1h04'        OK
detail     'occupee (depuis 7 min)'    OK
headline   'U3 - 1/8 machine(s) libre(s)'  OK
```

La librairie est utilisee via son **API Python** (`AsyncLaverint`), jamais en
appelant le CLI en sous-processus.

## Contrainte : le quota TouchNPai est **partage entre tous les clients**

C'est le point structurant, et il est contre-intuitif. L'API expose trois paliers
`@nestjs/throttler` (visibles seulement sur une reponse **200**, pas sur un 429) :

| Palier | Limite | Fenetre |
| :--- | ---: | ---: |
| short | 25 | ~50 s |
| medium | 500 | ~7 min |
| long | 1000 | ~34 min |

Mais ces compteurs ne sont **pas segmentes par client**. Mesure sur une fenetre
reelle, en n'emettant qu'une requete toutes les 10 s :

```
 1s  200  short=21/25 reset=45
12s  200  short=14/25 reset=34
23s  200  short=5/25  reset=23
33s  200  short=1/25  reset=13
43s  429  Reached limit. Time until Block Expire: 52s
```

20 credits ont disparu en 33 s alors que ce processus n'en avait consomme que 3 :
le reste vient des autres utilisateurs de l'API. Quand le seau se vide, **tout le
monde est bloque**, puis il se remplit et le cycle recommence.

Deux consequences :

1. **Aucun intervalle de polling ne permet d'eviter les 429.** Se faire bloquer
   n'est pas la sanction d'un client trop gourmand, c'est un etat recurrent
   provoque par la charge agregee. Ralentir ne protege pas ; le cache doit donc
   toujours pouvoir etre servi. L'interface n'en parle pas : elle affiche les
   dernieres valeurs connues et la date de mise a jour, rien d'autre.
2. **Le blocage decompte tout seul et n'est pas rallonge par les requetes emises
   pendant sa duree** (mesure : 52 s -> 42 s -> 32 s sur des sondes espacees de
   10 s). Il faut donc suivre `retry-after-short` a la lettre et repartir aussitot :
   un backoff exponentiel ne ferait que sacrifier des fenetres ouvertes.

[`app/hub.py`](app/hub.py) est le **seul** point de sortie vers l'API :

| Mecanisme | Detail |
| :--- | :--- |
| Poller unique | Une seule boucle de fond pour tout le processus, quel que soit le nombre de navigateurs connectes. |
| Rafale courte | Les 5 requetes en ~6 s (`REQUEST_SPACING = 1.5 s`) pour tenir dans une seule fenetre ouverte et obtenir un instantane coherent. |
| Cadence | Un balayage par minute (`CYCLE_INTERVAL = 60 s`), soit 5 des ~25 requetes de la fenetre partagee. |
| Backoff fidele | Sur 429, attente de `retry-after-short` + 3 s, sans escalade. |
| Cache servant toujours | Le dernier etat connu reste affiche. |

Les deux cadences sont surchargeables : `LAVERIE_REQUEST_SPACING` et
`LAVERIE_CYCLE_INTERVAL` (secondes).

Les navigateurs n'interrogent que le cache local du serveur : ouvrir la page sur
dix telephones ne genere aucune requete supplementaire vers TouchNPai. C'est
d'autant plus important que le budget est commun a tout le campus.

## Beaucoup d'utilisateurs

Deux proprietes tenues par construction, et mesurees :

1. **Le trafic vers TouchNPai ne depend pas de l'audience.** Seul le hub appelle
   l'API, sur son horloge. Aucun chemin de requete HTTP ne touche TouchNPai :
   `/`, `/api/stream` et `/api/state` lisent tous le cache en memoire.
2. **Chaque visiteur ne recoit que ce qui a change.** Les rendus sont partages
   entre visiteurs ayant les memes filtres (6 batiments x 2 etats = 12 variantes
   au maximum), et une connexion reste silencieuse si sa propre vue est
   inchangee - comparaison de jeton en O(1) par visiteur.

Mesure avec 40 clients SSE simultanes sur 5 combinaisons de filtres, pendant 70 s :

```
requetes vers TouchNPai     : 2      (0,05 par client)
messages SSE par client     : 3      (et non 1 par tick)
octets par client           : 12 Ko
variantes rendues en cache  : 5      (et non 40 rendus)
```

`GET /api/health` expose `viewers`, `rendered_variants` et `upstream_requests`
pour verifier la propriete a tout moment : `upstream_requests` doit suivre le
rythme des balayages, jamais le nombre de visiteurs.

C'est aussi la raison pour laquelle l'age affiche est volontairement grossier
(« a l'instant » sous 90 s, puis les minutes) : un libelle a la seconde changerait
a chaque rendu et renverrait la page entiere a tout le monde plusieurs fois par
minute, pour une precision que personne ne lit.

## API HTTP

| Route | Description |
| :--- | :--- |
| `GET /` | L'interface. |
| `GET /api/state` | Instantane complet (tous batiments), servi depuis le cache. |
| `GET /api/buildings/{code}` | Un seul batiment, ex. `/api/buildings/U3`. |
| `GET /api/stream` | Flux SSE, un message par rafraichissement. |
| `GET /api/health` | Etat du poller (`healthy`, `throttled`, `version`). |
| `GET /api/docs` | Documentation OpenAPI. |

## A savoir sur les donnees

- L'API ne remonte que des **lave-linge** (`machine_type: "mal"`).
- `serial_number` identifie le terminal de paiement, pas la machine : plusieurs
  machines d'un meme batiment le partagent. L'identifiant fiable est `machine.id`
  (ex. `U3-2`), construit par `laverint`.
- `started_at` est en UTC ; l'affichage est calcule en heure locale du navigateur.

## Design

Le style reprend celui de [cal.minet.net](https://cal.minet.net) : fond
`gray-50`, chrome blanc colle en haut avec flou d'arriere-plan, cartes blanches
`rounded-xl` a ombres douces, accent `indigo-600`, pastilles arrondies, et les
ombres teintees caracteristiques du site sur les elements « disponibles ».
Les jetons de la palette Tailwind utilisee la-bas sont repris a la main dans
[`static/style.css`](static/style.css), pour garder un seul fichier CSS sans
etape de build ni CDN.

## Structure

```
app/hub.py        poller de fond, cache partage, backoff, diffusion SSE
app/render.py     formulation, calquee sur laverint.cli
app/views.py      etat du hub + filtres -> texte fini pour les templates
app/main.py       routes FastAPI ; le SSE pousse du HTML rendu
app/templates/    index.html, _tabs.html, _view.html (Jinja2)
static/           style.css, app.js (97 lignes, aucune mise en forme)
```

Le decoupage tient en une phrase : `hub` sait *quand*, `render` sait *comment le
dire*, `views` sait *quoi montrer*, les templates savent *ou le mettre*.
