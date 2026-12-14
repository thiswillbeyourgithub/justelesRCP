<!-- Version française. English version: README.en.md
     IMPORTANT : README.md (FR) et README.en.md (EN) doivent rester synchronisés.
     Quand vous modifiez l'un, mettez l'autre à jour en conséquence. -->

<p align="center"><img src="src/logo.svg" width="128" height="128" alt="Logo justelesRCP"></p>

# justelesRCP

### 🌐 Site en ligne : **[justelesrcp.olicorne.org](https://justelesrcp.olicorne.org)**

*Read this in [English](README.en.md).*

*Sites frères : **[psychiathèque](https://psychiatheque.olicorne.org)**, les recommandations de bonne pratique en psychiatrie, avec le passage surligné sur la page du PDF officiel ; **[justelaCIM](https://cim.olicorne.org)**, la CIM-10 et la CIM-11 en recherche sémantique, où vous décrivez avec vos mots pour obtenir le code.*

**Juste les RCP (résumés des caractéristiques du produit) de tous les médicaments
français et européens**. Un site statique rapide, sans pub et sans compte, qui
donne accès aux RCP publiés par l'ANSM et par l'EMA. L'objectif : aider soignants et
patients à trouver plus vite une information fiable et officielle, sans publicité
et sans sacrifier leur vie privée. Une alternative légère aux sites de médicaments
lents et à but lucratif.

- Chaque page est un fichier statique précalculé : aucun serveur applicatif,
  aucune base de données, rien à traquer côté visiteur.
- Recherche instantanée sur ~15 600 médicaments, plus des pages de navigation
  A-Z pensées pour les moteurs de recherche (plan du site, liens canoniques,
  données structurées et fil d'Ariane sur chaque page).
- Page de résultats partageable : `justelesrcp.olicorne.org/?q=sertraline` liste tous les
  médicaments correspondants (nom commercial ou substance active). C'est aussi ce
  qui s'affiche si vous appuyez sur Entrée sans choisir de suggestion.
- Journal des versions : après une mise à jour du site, une fenêtre « Quoi de neuf ? »
  résume en langage clair ce qui a changé depuis votre dernière visite (consultable à
  tout moment depuis la page « À propos »).
- Visite guidée intégrée : au premier passage (ou via le lien « Visite guidée » en
  bas de page, ou l'adresse `?tour=1`), un tour interactif présente la recherche,
  puis, sur un exemple concret, les dates de mise à jour, la source officielle, le
  sommaire, la recherche sémantique et les médicaments liés.
- **Recherche en langage naturel à l'intérieur d'un RCP** : posez une question
  telle que « puis-je le prendre enceinte ? » et la page met en avant les
  passages qui répondent au *sens* de votre question, pas seulement aux mots
  exacts. Votre question est analysée sur notre propre serveur puis aussitôt
  oubliée : jamais enregistrée, jamais transmise à un tiers. Le modèle utilisé
  par défaut est
  [jinaai/jina-embeddings-v5-text-small](https://huggingface.co/jinaai/jina-embeddings-v5-text-small)
  (multilingue, exécuté localement en ONNX, licence CC BY-NC 4.0 : ce site est
  gratuit et sans publicité).
- Liens croisés entre médicaments : chaque page relie automatiquement les noms de
  médicaments et de substances qu'elle cite vers leurs propres pages (jamais un
  lien mort). Ces liens sont ajoutés par justelesRCP et ne font pas partie du
  texte officiel.
- Médicaments à autorisation européenne (dont le RCP est publié par l'EMA et non
  par l'ANSM, ex. Abilify) : leur RCP officiel est récupéré, converti et affiché
  ici, avec un lien vers le document source de l'EMA.
- Utilisable par les assistants IA (Claude, ChatGPT, Le Chat...) via
  [`/llms.txt`](#utilisable-par-les-ia), sans serveur MCP.
- Mesure d'audience respectueuse de la vie privée (umami : sans cookies, sans
  traçage publicitaire). Site hébergé en France.

> [!CAUTION]
> **Prototype en développement.** Certaines fonctionnalités manquent et des
> bugs sont probables.

## Comment ça marche

Le point de départ est le
[dernier export en masse des RCP de l'ANSM](https://www.data.gouv.fr/datasets/base-de-donnees-publique-des-medicaments-defi-idoc-sante),
**figé au 2 mai 2022** : c'est le seul export HTML complet qui existe (le téléchargement
officiel quotidien de la BDPM ne contient que des métadonnées, pas le texte des
RCP). Ce socle ne couvre que l'ANSM, pas les médicaments à autorisation
européenne.

À partir de là, le contenu est rafraîchi **progressivement** : un service de fond
récupère les pages officielles quelques-unes à la fois, toutes les quelques
minutes, en commençant par les médicaments les plus consultés, et n'importe quel
lecteur peut demander le rafraîchissement immédiat d'une page via un bouton. Au
fil du temps on aboutit à une **copie locale à jour** des données, sans jamais
solliciter agressivement les sites sources : requêtes peu fréquentes, limitées en
débit, et une seule requête même si plusieurs lecteurs consultent la même page.

Les **nouveaux médicaments** sont détectés automatiquement : chaque jour, le catalogue officiel de la BDPM est re-téléchargé et comparé au précédent, et chaque médicament apparu est récupéré en priorité (auprès de l'EMA s'il a une autorisation européenne, sinon de l'ANSM), puis rendu trouvable par la recherche. Le même passage repère les RCP que l'EMA a révisés. La page [/status](https://justelesrcp.olicorne.org/status) liste ces découvertes, leur source et leur état d'indexation.

Pour les médicaments à autorisation européenne, le RCP est publié par l'EMA sous
forme de PDF. J'ai posé la question à l'EMA : ils m'ont confirmé qu'il fallait le
récupérer nous-mêmes ainsi, faute d'accès prévu aux RCP. justelesRCP télécharge
donc ce PDF officiel, le convertit en page lisible et renvoie toujours vers le
document source.

Tout le rendu est précalculé : au moment de servir les pages, rien de dynamique ne
tourne. La recherche en langage naturel et le rafraîchissement à la demande sont
deux petits services compagnons optionnels et durcis, séparés du serveur web.

Pour l'exécuter vous-même ou pour l'architecture détaillée, voir
[CLAUDE.md](CLAUDE.md) et le dossier [docs/architecture/](docs/architecture/).

## Source des données et licence

Les données proviennent de la
[base de données publique des médicaments (BDPM)](https://base-donnees-publique.medicaments.gouv.fr/telechargement),
publiée par l'ANSM, réutilisées sous
[Licence Ouverte / Etalab 2.0](https://www.etalab.gouv.fr/licence-ouverte-open-licence/)
dans le respect de cette licence : citation de la source et de sa date, aucune
altération du sens, aucune suggestion de caractère officiel. Le socle des RCP date
du 2 mai 2022, le contenu peut donc être ancien même si les pages sont
progressivement rafraîchies. justelesRCP n'est affilié à aucune autorité (ANSM,
HAS, EMA…) et ne remplace pas un avis médical professionnel.

## Utilisable par les IA

Collez une fois [`justelesrcp.olicorne.org/llms.txt`](https://justelesrcp.olicorne.org/llms.txt) dans Claude, ChatGPT, Le Chat de Mistral, Gemini ou tout assistant capable de lire une page web, et demandez-lui de retenir le site. Cette page lui explique comment trouver un médicament (`/md/browse/<lettre>`, la liste A-Z) et lire son RCP en texte brut (`/md/rcp/<CIS>-<nom>`, la même adresse que la page, précédée de `/md`). Il peut alors citer la rubrique exacte du RCP officiel (posologie, contre-indications, grossesse...) au lieu de répondre de mémoire.

Ces pages Markdown sont produites à la demande à partir de la page servie elle-même, donc elles disent exactement ce qu'elle dit, sous une première ligne, « justelesRCP, par Olivier Cornelis, psychiatre et développeur (https://justelesrcp.olicorne.org) », pour qu'une page citée hors contexte nomme encore le site et son auteur, et une deuxième qui demande à l'assistant de citer cette source à la personne à qui il répond, pour qu'elle puisse remonter à ce qu'on lui dit et le vérifier (`llms.txt` demande la même chose là où il explique comment citer). Elles ne sont pas indexées par les moteurs de recherche (`X-Robots-Tag: noindex`), et leur débit est limité par IP. Si la mesure d'audience est configurée, chaque lecture compte comme une vue de page, avec le chemin et le nom de l'assistant (jamais d'adresse IP).

**Pourquoi pas de serveur MCP ?** Le [Model Context Protocol](https://fr.wikipedia.org/wiki/Model_Context_Protocol) est l'autre façon courante de brancher un site sur un assistant IA, mais il exige un programme serveur qui tourne à côté du site, un connecteur que chaque utilisateur doit ajouter à la main, et un entretien continu au fil des évolutions du protocole. C'est aussi davantage de surface d'attaque. justelesRCP suit plutôt la convention [`/llms.txt`](https://llmstxt.org) : du texte brut que tout assistant capable de lire une page web peut utiliser sans rien installer.

## Des questions ?

Le plus simple est de lire le code, d'ouvrir une *issue*, ou de me contacter via
[olicorne.org/fr/contact](https://olicorne.org/fr/contact).

## Crédits

Réalisé avec l'aide de [Claude Code](https://claude.com/claude-code). Police [Atkinson Hyperlegible Next](https://github.com/googlefonts/atkinson-hyperlegible-next) du Braille Institute (SIL OFL 1.1), embarquée dans `src/fonts/`.
