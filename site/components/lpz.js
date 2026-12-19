import {useState} from "react";
import React, {Component} from "react";
import classNames from 'classnames';
import Cookies from 'js-cookie'

const BETTV_DATA_URL = "/bettv-data/bettv.json";


const computeLpzEncounterProbability = (lpz_a, lpz_b) => {
    let exponent = (lpz_b - lpz_a) / 150;
    return 1 / (1 + Math.pow(10, exponent))
}

const computeLpzEncounterDelta = (initial_lpz, base, lpz_encounter) => {
    let probability = computeLpzEncounterProbability(initial_lpz, lpz_encounter.lpz);
    if (lpz_encounter.win === 'yes') {
        return Math.round((1 - probability) * base);
    }
    if (lpz_encounter.win === 'no') {
        return -Math.round(probability * base);
    }
    return 0;
}

const computeLpzAggregateDelta = (initial_lpz, base, lpz_encounters) => {
    return lpz_encounters.reduce((accumulator, lpz_encounter) => {
        return accumulator + computeLpzEncounterDelta(initial_lpz, base, lpz_encounter);
    }, 0);
}


const formatDelta = (delta) => {
    return `${delta >= 0 ? "+ " : "- "}${Math.abs(delta)}`;
}
const formatProbability = (p) => {
    return `${Math.round(p * 100)}%`;
}

const formatLpz = (lpz) => {
    return Math.round(lpz);
}

class Lpz extends Component {
    base_modifiers = {
        age_lt_16: 4,
        age_lt_21: 4,
        encounters_lt_30: 4,
        encounters_recent_lt_15: 4
    }
    field_labels = {
        age_lt_16: '< 16',
        age_lt_21: '< 21',
        encounters_lt_30: '< 30 Spiele',
        encounters_recent_lt_15: '< 15 Spiele nach einem Jahr Pause',
        initial_lpz: 'LPZ',
        base: "Basis",
    }

    constructor(props) {
        super(props);
        this.state = {
            base_modifiers: {},
            initial_lpz: Number(Cookies.get('initial_lpz')) || 1428,
            lpz_encounters: [],
            projectionPlayers: [],
            recentPlayers: [],
            projectionError: false,
            selectorOpen: false,
            loadedProjection: null,
            projectionSelectionId: 0,
        };
    }

    componentDidMount() {
        fetch(`${BETTV_DATA_URL}?t=${Date.now()}`, {cache: "no-store"})
            .then((response) => {
                if (!response.ok) throw new Error(`HTTP ${response.status}`);
                return response.json();
            })
            .then((payload) => {
                const teamMap = {};
                (payload.teams || []).forEach((team) => { teamMap[team.id] = team; });
                const prepare = (items, kind) => (items || []).map((item) => {
                    const games = item.games || [];
                    const latest = item.latest_game || (games.length > 0 ? games[games.length - 1] : null);
                    const latestGame = latest ? {
                        ...latest,
                        opponentName: (teamMap[latest.opponent_team_id] || {}).name || "Gegner",
                    } : null;
                    return {
                        ...item,
                        teamName: (teamMap[item.team_id] || {}).name || "Mannschaft",
                        latestGame,
                        _kind: kind,
                    };
                });
                const players = prepare(payload.projections, "projection");
                const pendingIds = new Set(players.map((player) => player.player_id));
                const recentPlayers = prepare(payload.recent_players, "recent")
                    .filter((player) => !pendingIds.has(player.player_id));
                this.setState({projectionPlayers: players, recentPlayers});
            })
            .catch(() => this.setState({projectionError: true}));
    }

    selectProjection = (projection) => {
        const game = projection.latestGame;
        if (!game) return;
        this.setState((prevState) => {
            const selectionId = prevState.projectionSelectionId + 1;
            const calculator = projection.calculator || {
                starting_lpz: game.starting_lpz,
                encounters: game.encounters || [],
            };
            const startingLpz = Number(
                calculator.starting_lpz !== undefined && calculator.starting_lpz !== null
                    ? calculator.starting_lpz
                    : (projection.official_lpz !== undefined && projection.official_lpz !== null ? projection.official_lpz : game.starting_lpz)
            );
            const fallbackOpponentLpz = Math.round(startingLpz / 10) * 10;
            let unknownCount = 0;
            const encounters = (calculator.encounters || []).map((encounter, index) => {
                const known = encounter.opponent_lpz !== null && encounter.opponent_lpz !== undefined;
                if (!known) unknownCount += 1;
                return {
                    _key: `projection-${projection.player_id}-${game.game_id}-${selectionId}-${index}`,
                    lpz: known ? encounter.opponent_lpz : fallbackOpponentLpz,
                    win: encounter.win ? "yes" : "no",
                    opponent_position: encounter.opponent_position,
                    lpz_known: known,
                };
            });
            return {
                initial_lpz: startingLpz,
                lpz_encounters: encounters,
                base_modifiers: {},
                selectorOpen: false,
                loadedProjection: {...projection, _unknownCount: unknownCount},
                projectionSelectionId: selectionId,
            };
        });
    }

    getBase = () => {
        return Object.keys(this.state.base_modifiers).reduce(
            (accumulator, currentValue) => accumulator + this.base_modifiers[currentValue],
            16
        )
    }

    setModifier = (name, value) => {
        this.setState((prevState) => {
            const base_modifiers = {...prevState.base_modifiers};
            if (value) {
                base_modifiers[name] = value;
            } else {
                delete base_modifiers[name];
            }
            return {base_modifiers, loadedProjection: null};
        });

    }

    setLpzEncounter = (lpz_encounter) => {
        this.setState((prevState) => {
            const lpz_encounters = prevState.lpz_encounters.slice();
            lpz_encounters[lpz_encounter.index] = {
                ...(lpz_encounters[lpz_encounter.index] || {}),
                ...lpz_encounter,
            };
            return {lpz_encounters, loadedProjection: null};
        });
    }

    setInitialLpz = (initial_lpz) => {
        this.setState({initial_lpz: Number(initial_lpz), loadedProjection: null});
    }


    addLpzEncounter = (lpz_encounter) => {
        this.setState((prevState) => {
            const lpz_encounters = prevState.lpz_encounters.slice();
            lpz_encounters.push({
                ...lpz_encounter,
                _key: `manual-${Date.now()}-${lpz_encounters.length}`,
            });
            return {lpz_encounters, loadedProjection: null};
        });
    }


    removeLpzEncounter = (index) => {
        this.setState((prevState) => {
            delete prevState.lpz_encounters[index];
            return prevState
        });
    }

    render() {
        let delta = computeLpzAggregateDelta(this.state.initial_lpz, this.getBase(), this.state.lpz_encounters);
        const hasProjectionChoices = this.state.projectionPlayers.length > 0 || this.state.recentPlayers.length > 0;
        Cookies.set('initial_lpz', this.state.initial_lpz + delta)
        return (
            <>
                <div className={classNames("grid grid-cols-2 gap-5 max-w-24 w-full")}>

                    <fieldset className="relative">
                        <label>Meine LPZ</label>
                        {hasProjectionChoices ? (
                            <>
                        <button
                            type="button"
                            onClick={() => this.setState((prevState) => ({selectorOpen: !prevState.selectorOpen}))}
                            className="p-1 w-full text-center border border-gray-400 rounded bg-white cursor-pointer">
                            {this.state.initial_lpz}
                            <span className="text-xs text-gray-600"> · Aktuell ▾</span>
                        </button>
                        {this.state.selectorOpen && (
                            <div className="absolute z-20 left-0 mt-1 w-72 bg-white border border-gray-300 rounded shadow-lg p-2 text-left">
                                <div className="flex items-start justify-between gap-2 mb-1">
                                    <div className="text-sm font-bold">Aktuell</div>
                                    <button type="button" onClick={() => this.setState({selectorOpen: false})}
                                            className="bg-transparent border-0 px-1 cursor-pointer">×</button>
                                </div>
                                {this.state.projectionError && (
                                    <div className="text-xs text-red-700">Vorschauen konnten nicht geladen werden.</div>
                                )}
                                {!this.state.projectionError && this.state.projectionPlayers.length === 0 && this.state.recentPlayers.length === 0 && (
                                    <div className="text-sm text-gray-600">Keine offenen LPZ-Berechnungen oder Spiele der letzten 48 Stunden.</div>
                                )}
                                {this.state.projectionPlayers.length > 0 && (
                                    <div>
                                        <div className="text-xs font-bold uppercase text-gray-500 mt-1 mb-1">Offene LPZ-Vorschauen</div>
                                        <div className="max-h-64 overflow-y-auto">
                                            {this.state.projectionPlayers.map((projection) => (
                                                <button key={`projection-${projection.player_id}`} type="button"
                                                        onClick={() => this.selectProjection(projection)}
                                                        className="w-full text-left bg-transparent border-0 border-b border-gray-100 py-1.5 px-1 cursor-pointer hover:bg-green-50">
                                                    <div className="flex justify-between gap-2">
                                                        <span className="font-bold text-gray-800">{projection.teamName} · {projection.position || "–"}</span>
                                                        <span className={projection.delta > 0 ? "text-green-800 font-bold" : projection.delta < 0 ? "text-red-700 font-bold" : "text-gray-500 font-bold"}>
                                                            {projection.delta > 0 ? "+" : ""}{projection.delta}
                                                        </span>
                                                    </div>
                                                    <div className="text-xs text-gray-600">
                                                        {projection.official_lpz} → {projection.projected_lpz}
                                                    </div>
                                                    {projection.latestGame && (
                                                        <div className="text-xs text-gray-500">gegen {projection.latestGame.opponentName}</div>
                                                    )}
                                                </button>
                                            ))}
                                        </div>
                                    </div>
                                )}
                                {this.state.recentPlayers.length > 0 && (
                                    <div>
                                        <div className="text-xs font-bold uppercase text-gray-500 mt-2 mb-1">Spiele der letzten 48 Stunden</div>
                                        <div className="max-h-64 overflow-y-auto">
                                            {this.state.recentPlayers.map((recent) => (
                                                <button key={`recent-${recent.player_id}`} type="button"
                                                        onClick={() => this.selectProjection(recent)}
                                                        className="w-full text-left bg-transparent border-0 border-b border-gray-100 py-1.5 px-1 cursor-pointer hover:bg-green-50">
                                                    <div className="flex justify-between gap-2">
                                                        <span className="font-bold text-gray-800">{recent.teamName} · {recent.position || "–"}</span>
                                                        <span className={recent.delta > 0 ? "text-green-800 font-bold" : recent.delta < 0 ? "text-red-700 font-bold" : "text-gray-500 font-bold"}>
                                                            {recent.delta > 0 ? "+" : ""}{recent.delta}
                                                        </span>
                                                    </div>
                                                    <div className="text-xs text-gray-600">
                                                        {recent.starting_lpz} → {recent.projected_lpz}
                                                    </div>
                                                    {recent.latestGame && (
                                                        <div className="text-xs text-gray-500">gegen {recent.latestGame.opponentName}</div>
                                                    )}
                                                </button>
                                            ))}
                                        </div>
                                    </div>
                                )}
                                <div className="border-t border-gray-200 mt-2 pt-2">
                                    <label className="text-xs">LPZ manuell</label>
                                    <input
                                        className="p-1 w-20 text-center border border-gray-300 rounded"
                                        name="lpz" inputMode="decimal" min="1" max="2500" step="1"
                                        onChange={(event) => this.setInitialLpz(event.target.value)}
                                        type="number" value={this.state.initial_lpz}/>
                                </div>
                            </div>
                        )}
                            </>
                        ) : (
                            <input
                                className={classNames("p-1 w-20 text-center focus:ring-blue-500 focus:border-blue-500")}
                                name="lpz" inputMode="decimal" min="1" max="2500" step="1"
                                onChange={(event) => this.setInitialLpz(event.target.value)}
                                type="number" value={this.state.initial_lpz}/>
                        )}
                    </fieldset>

                    <details>
                        <summary>{this.field_labels.base} <span
                            className={""}>{this.getBase()}</span></summary>
                        <fieldset>
                            {Object.keys(this.base_modifiers).map((name, index) => <fieldset key={index}>
                                <label><input
                                    name={name}
                                    onChange={(event) => {
                                        this.setModifier(name, event.target.checked);
                                    }}
                                    value={1}
                                    type="checkbox"/> <span>{this.field_labels[name]}</span></label>
                            </fieldset>)}
                        </fieldset>
                    </details>

                    {
                        this.state.lpz_encounters.map((value, index) => {
                            if (!value) return null;
                            return <LpzEncounter
                                key={value._key || index}
                                index={index}
                                value={value}
                                base={this.getBase()}
                                initial_lpz={this.state.initial_lpz}
                                onChange={this.setLpzEncounter}
                                onRemove={this.removeLpzEncounter}
                            />
                        })
                    }
                </div>

                <div>
                    <button
                        className={"my-3 w-full p-2 bg-gray-100 border rounded"}
                        onClick={() => this.addLpzEncounter({})}
                    >Spiel hinzufügen
                    </button>
                    {this.state.loadedProjection && (
                        <div className="text-sm bg-green-50 border border-green-200 rounded p-2 my-2">
                            {this.state.loadedProjection._kind === "recent" ? "Spiel geladen" : "Vorschau geladen"}: <strong>{this.state.loadedProjection.teamName}{this.state.loadedProjection.position ? ` · ${this.state.loadedProjection.position}` : ""}</strong>
                            {this.state.loadedProjection.latestGame ? ` · gegen ${this.state.loadedProjection.latestGame.opponentName}` : ""}
                            {this.state.loadedProjection._unknownCount > 0 && (
                                <div className="text-xs text-gray-600 mt-1">
                                    Für {this.state.loadedProjection._unknownCount === 1 ? "ein Einzel" : `${this.state.loadedProjection._unknownCount} Einzel`} ist keine Gegner-LPZ bei BETTV hinterlegt; Platzhalter bitte prüfen.
                                </div>
                            )}
                        </div>
                    )}
                    <div
                        className={classNames(
                            "border-2 text-center px-2 py-2 rounded font-bold", {
                                "bg-gray-200 border-gray-800": delta === 0,
                                "bg-green-200 border-green-800": delta > 0,
                                "border-red-800 bg-red-200": delta < 0
                            })}>
                        {formatLpz(this.state.initial_lpz)} {formatDelta(delta)} = {formatLpz(this.state.initial_lpz + delta)}
                    </div>

                </div>
            </>


        )
    }
}

const LpzEncounterDelta = ({delta}) => (
    <div className={`whitespace-nowrap font-bold`}>{formatDelta(delta)}</div>
)

const LpzEncounterProbability = ({lpz_a, lpz_b}) => {
    const probability = computeLpzEncounterProbability(lpz_a, lpz_b);
    return <div
        className={`whitespace-nowrap italic text-xs`}>P = {formatProbability(probability)}</div>

}

const LpzEncounter = ({index, value, onChange, onRemove, initial_lpz, base}) => {
    const [lpz, setLpz] = useState(value && value.lpz !== undefined ? value.lpz : Math.round(initial_lpz / 10) * 10);
    const [win, setWin] = useState(value && value.win ? value.win : "");
    const delta = computeLpzEncounterDelta(initial_lpz, base, {
        lpz, win
    });
    return <div className={classNames(
        "p-1 rounded max-w-24 w-full relative border-2", {
            "border-green-800 bg-green-200": win === 'yes',
            "border-red-800 bg-red-200": win === 'no',
        })}>

        <button
            className={"px-1.5 absolute right-0 top-0"}
            onClick={() => onRemove(index)}
        >×
        </button>

        <div>
            {value && value.opponent_position && (
                <div className="text-xs text-gray-600 text-center truncate px-1" title={`Gegner ${value.opponent_position}`}>
                    Gegner {value.opponent_position}{value.lpz_known === false ? " · LPZ unbekannt" : ""}
                </div>
            )}
            <fieldset
                className={classNames("text-center", {
                        "border-green-800 bg-green-200": win === 'yes',
                        "border-red-800 bg-red-200": win === 'no',
                    }
                )}>
                <input
                    className={classNames("p-1 w-20 text-center focus:ring-blue-500 focus:border-blue-500", {
                        "border-green-800 bg-green-200": win === 'yes',
                        "border-red-800 bg-red-200": win === 'no',
                    })}
                    onChange={(e) => {
                        const nextLpz = e.target.value;
                        setLpz(nextLpz);
                        onChange({
                            index,
                            win,
                            lpz: nextLpz
                        })
                    }}
                    inputMode="decimal"
                    min="1"
                    max="2500" step="1"
                    type="number"
                    value={lpz}
                />

            </fieldset>

            <div className={"grid grid-cols-2 gap-0"}>
                <label
                    className={classNames(
                        "text-center rounded-lg mb-3",
                        {
                            "": win === 'yes',
                            "cursor-pointer": win === 'no',
                        },
                        "border-2 border-transparent hover:bg-green-200 hover:border-green-800")}>
                    <input
                        className={'hidden'}
                        name={`win[${index}]`}
                        checked={win === "yes"}
                        onChange={(e) => {
                            setWin(e.target.value)
                            onChange({
                                index,
                                lpz,
                                win: e.target.value
                            })
                        }}
                        value="yes"
                        type="radio"/>

                    <span className={""}> Gewinn  </span>

                    <LpzEncounterProbability lpz_a={initial_lpz} lpz_b={lpz}/>
                    {win === "yes" && <LpzEncounterDelta delta={delta}/>}

                </label>

                <label
                    className={classNames(
                        "text-center rounded-lg mb-3",
                        {
                            "": win === 'no',
                            "cursor-pointer": win === 'yes',
                        },
                        "border-2 border-transparent hover:bg-red-200 hover:border-red-800")}>
                    <input
                        className={'hidden'}
                        name={`win[${index}]`}
                        checked={win === "no"}
                        onChange={(e) => {
                            setWin(e.target.value)
                            onChange({
                                index,
                                lpz,
                                win: e.target.value
                            })
                        }}
                        value="no"
                        type="radio"/>
                    <span> Verlust  </span>
                    <LpzEncounterProbability lpz_a={lpz} lpz_b={initial_lpz}/>
                    {win === "no" && <LpzEncounterDelta delta={delta}/>}

                </label>

            </div>
        </div>
    </div>


}

export default Lpz;
