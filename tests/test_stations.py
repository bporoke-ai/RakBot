import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from helpers import check, summary
import stations

# совпадения имён: точное > без регистра > уникальная подстрока
check("exact name", stations.match_station("Южный") == "Южный", stations.match_station("Южный"))
check("exact full name", stations.match_station("Южный Нижегородск") == "Южный Нижегородск")
check("casefold", stations.match_station("лыткарино") == "Лыткарино")
check("unique substring", stations.match_station("арзам") == "Арзамас", stations.match_station("арзам"))
check("exact beats ambiguity", stations.match_station("нижегородск") == "Нижегородск", stations.match_station("нижегородск"))
check("ambiguous substring", stations.match_station("нижего") is None)
check("ambiguity token южн", stations.match_station("южн") is None)
check("empty input", stations.match_station("  ") is None)

# 500 м, горизонтальная дальность
point = stations.STATIONS["Арзамас"]
check("station_at exact", stations.station_at(point) == "Арзамас")
check("station_at list", stations.station_at(list(point)) == "Арзамас")
close = (point[0] + 300, point[1] - 100, point[2] + 50)
check("within radius", stations.station_at(close) == "Арзамас")
far = (point[0] + 600, point[1], point[2])
check("beyond radius", stations.station_at(far) is None)
check("z ignored", stations.station_at((point[0], point[1], 9999.0)) == "Арзамас")

# nearest_station
name, meters = stations.nearest_station((point[0] + 10, point[1] + 10, 0))
check("nearest picks closest", name == "Арзамас" and abs(meters - 14.14) < 1, (name, meters))
check("malformed position", stations.nearest_station([1, 2]) is None and stations.nearest_station("x") is None)

summary()
