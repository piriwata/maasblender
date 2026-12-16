# SPDX-FileCopyrightText: 2022 TOYOTA MOTOR CORPORATION and MaaS Blender Contributors
# SPDX-License-Identifier: Apache-2.0
import logging
import unittest
from datetime import date, datetime, time, timedelta

from core import EventType, Group, Network, Service, Stop, StopTime, Trip
from simulation import CarSetting, Simulation

logger = logging.getLogger(__name__)
BASE_DATE = date(2022, 1, 1)


def run(simulation: Simulation, until: float):
    events = []
    while simulation.peek() < until:
        _ = simulation.step()
        events.extend(simulation.event_queue.events)

    if simulation.env.now < until:
        # expect nothing to happen. just let time forward.
        simulation.env.run(until=until)
    return events


def run_until_reserved(simulation: Simulation):
    events = []

    while True:
        simulation.step()
        step_events = simulation.event_queue.events
        events.extend(step_events)
        for event in step_events:
            if event["eventType"] == "RESERVED":
                return events


def make_three_stop_network():
    stops = {
        stop_id: Stop(stop_id=stop_id, name=..., lat=..., lng=...)
        for stop_id in ("Stop1", "Stop2", "Stop3")
    }
    network = Network()
    network.add_edge("Stop1", "Stop2", 30, with_rev=True)
    network.add_edge("Stop1", "Stop3", 15, with_rev=True)
    network.add_edge("Stop2", "Stop3", 20, with_rev=True)
    return stops, network


class OneMobilityTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.base_datetime = datetime.combine(BASE_DATE, time())
        self.stops, self.network = make_three_stop_network()
        self.stop1 = self.stops["Stop1"]
        self.stop2 = self.stops["Stop2"]
        self.stop3 = self.stops["Stop3"]
        self.trip = Trip(
            service=Service(
                start_date=self.base_datetime.date(),
                end_date=self.base_datetime.date() + timedelta(days=1),
                monday=True,
                tuesday=True,
                wednesday=True,
                thursday=True,
                friday=True,
                saturday=True,
                sunday=True,
            ),
            stop_time=StopTime(
                group=Group(
                    group_id=...,
                    name=...,
                    locations=[stop for stop in self.stops.values()],
                ),
                start_window=timedelta(hours=1),
                end_window=timedelta(hours=23),
            ),
        )

        self.simulation = Simulation(
            start_time=self.base_datetime,
            enable_ortools=True,
            board_time=0,
            max_delay_time=30,
            network=self.network,
            trips={"trip": self.trip},
            settings=[
                CarSetting(
                    mobility_id="trip",
                    trip=self.trip,
                    capacity=2,
                    stop=self.stop1,
                )
            ],
        )
        self.simulation.start()

    def test_midnight_reservation_uses_latest_plan_at_opening(self):
        # Keep the vehicle parked after a midnight booking. A second booking
        # changes the first pickup, so the vehicle should follow the revised
        # route at opening and match the quoted passenger times.
        sim = self.simulation
        car = sim.car_manager.mobilities["trip"]
        sim.reserve_user("User1", "DemandA", "Stop2", "Stop3", 110)
        (first_reservation,) = run(sim, until=30)
        self.assertEqual(first_reservation["time"], 0)
        self.assertTrue(first_reservation["details"]["success"])
        self.assertEqual(car.stop, self.stop1)

        sim.reserve_user("User2", "DemandB", "Stop3", "Stop2", 75)
        (second_reservation,) = run(sim, until=60)
        (route,) = second_reservation["details"]["route"]
        self.assertEqual((route["dept"], route["arrv"]), (75, 95))
        self.assertEqual(car.stop, self.stop1)

        sim.ready_to_depart("User2")
        sim.ready_to_depart("User1")
        events = run(sim, until=131)
        vehicle_events = [
            (
                event["eventType"],
                event["time"],
                event["details"]["location"]["locationId"],
            )
            for event in events
            if event["details"]["userId"] is None
        ]
        self.assertEqual(
            vehicle_events[:2],
            [
                (EventType.DEPARTED, 60, "Stop1"),
                (EventType.ARRIVED, 75, "Stop3"),
            ],
        )
        self.assertEqual(
            [
                (event["eventType"], event["time"])
                for event in events
                if event["details"]["userId"] == "User2"
            ],
            [
                (EventType.DEPARTED, route["dept"]),
                (EventType.ARRIVED, route["arrv"]),
            ],
        )
        self.assertEqual(car.stop, self.stop3)

    def test_pickup_at_opening_after_a_day_off(self):
        # A passenger already waiting at the depot can board exactly when
        # service resumes after a day off.
        self.trip.service.append_exception(self.base_datetime.date(), added=False)
        sim = self.simulation
        car = sim.car_manager.mobilities["trip"]
        sim.reserve_user("User1", "DemandA", "Stop1", "Stop2", 1500)
        (reservation,) = run(sim, until=1)
        self.assertTrue(reservation["details"]["success"])
        sim.ready_to_depart("User1")

        self.assertEqual(run(sim, until=1500), [])
        self.assertEqual(car.stop, self.stop1)
        passenger_departure, vehicle_departure = run(sim, until=1501)
        self.assertEqual(
            [
                (e["eventType"], e["time"], e["details"]["userId"])
                for e in (passenger_departure, vehicle_departure)
            ],
            [
                (EventType.DEPARTED, 1500, "User1"),
                (EventType.DEPARTED, 1500, None),
            ],
        )

    def test_no_operation_without_reservations(self):
        self.assertEqual(self.simulation.peek(), float("inf"))
        triggered_events = run(self.simulation, until=24 * 60)
        expected_events = []
        self.assertEqual(expected_events, triggered_events)

    def test_a_single_user_lifetime(self):
        run(self.simulation, until=480.0)

        self.simulation.reserve_user(
            user_id="User1",
            demand_id="DemandA",
            org="Stop1",
            dst="Stop2",
            dept=490.0,
        )
        triggered_events = run(self.simulation, until=480.1)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 480.0,
                    "details": {
                        "success": True,
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dept": 490.0,
                                "arrv": 520.0,
                            }
                        ],
                    },
                }
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart(user_id="User1")
        triggered_events = run(self.simulation, until=1440)
        self.assertEqual(
            [
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 520.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 520.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 1440.0 - 60,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 1440.0 - 60 + 30,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

    def test_a_user_twice_lifetime(self):
        run(self.simulation, until=480.0)

        self.simulation.reserve_user(
            user_id="User1",
            demand_id="DemandA",
            org="Stop1",
            dst="Stop2",
            dept=490.0,
        )
        triggered_events = run(self.simulation, until=481)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 480.0,
                    "details": {
                        "success": True,
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dept": 490.0,
                                "arrv": 520.0,
                            }
                        ],
                    },
                }
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart(user_id="User1")
        triggered_events = run(self.simulation, until=530)
        self.assertEqual(
            [
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 520.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 520.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

        self.simulation.reserve_user(
            user_id="User1",
            demand_id="DemandA",
            org="Stop1",
            dst="Stop2",
            dept=550.0,
        )
        triggered_events = run(self.simulation, until=551)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 530.0,
                    "details": {
                        "success": True,
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dept": 560.0,
                                "arrv": 590.0,
                            }
                        ],
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 530.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart(user_id="User1")
        triggered_events = run(self.simulation, until=610)
        self.assertEqual(
            [
                {
                    "eventType": EventType.ARRIVED,
                    "time": 560.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 560.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 560.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 590.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 590.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

    def test_two_users_in_two_round_trips_lifetime(self):
        run(self.simulation, until=480.0)

        self.simulation.reserve_user(
            user_id="User1",
            demand_id="DemandA",
            org="Stop1",
            dst="Stop2",
            dept=490.0,
        )
        triggered_events = run(self.simulation, until=481)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 480.0,
                    "details": {
                        "success": True,
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dept": 490.0,
                                "arrv": 520.0,
                            }
                        ],
                    },
                }
            ],
            triggered_events,
        )

        self.simulation.reserve_user(
            user_id="User2",
            demand_id="DemandB",
            org="Stop1",
            dst="Stop2",
            dept=550.0,
        )
        triggered_events = run(self.simulation, until=482)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 481.0,
                    "details": {
                        "success": True,
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dept": 550.0,
                                "arrv": 580.0,
                            }
                        ],
                    },
                }
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart(user_id="User1")
        self.simulation.ready_to_depart(user_id="User2")
        triggered_events = run(self.simulation, until=1440)
        self.assertEqual(
            [
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 520.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 520.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 520.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 550.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 550.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 550.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 580.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 580.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 1440.0 - 60,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 1440.0 - 60 + 30,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

    def test_reserve_while_moving(self):
        run(self.simulation, until=480.0)

        self.simulation.reserve_user(
            user_id="User1",
            demand_id="DemandA",
            org="Stop1",
            dst="Stop2",
            dept=490.0,
        )
        triggered_events = run(self.simulation, until=480.1)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 480.0,
                    "details": {
                        "success": True,
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dept": 490.0,
                                "arrv": 520.0,
                            }
                        ],
                    },
                }
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart(user_id="User1")

        triggered_events = run(self.simulation, until=500)
        self.assertEqual(
            [
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

        self.simulation.reserve_user(
            user_id="User2",
            demand_id="DemandB",
            org="Stop2",
            dst="Stop1",
            dept=510.0,
        )
        triggered_events = run(self.simulation, until=501)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 500.0,
                    "details": {
                        "success": True,
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dept": 520.0,
                                "arrv": 550.0,
                            }
                        ],
                    },
                }
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart(user_id="User2")
        triggered_events = run(self.simulation, until=1440)
        self.assertEqual(
            [
                {
                    "eventType": EventType.ARRIVED,
                    "time": 520.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 520.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 520.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 520.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 550.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 550.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

    def test_reserve_another_route_with_a_different_first_stop_while_moving(self):
        run(self.simulation, until=480.0)

        self.simulation.reserve_user(
            user_id="User1",
            demand_id="DemandA",
            org="Stop2",
            dst="Stop3",
            dept=560.0,
        )
        triggered_events = run(self.simulation, until=481)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 480.0,
                    "details": {
                        "success": True,
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop3", "lat": ..., "lng": ...},
                                "dept": 560.0,
                                "arrv": 580.0,
                            }
                        ],
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 480.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart(user_id="User1")

        run(self.simulation, until=485)
        self.simulation.reserve_user(
            user_id="User2",
            demand_id="DemandB",
            org="Stop3",
            dst="Stop2",
            dept=520.0,
        )
        triggered_events = run(self.simulation, until=486)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 485.0,
                    "details": {
                        "success": True,
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop3", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dept": 530.0,
                                "arrv": 550.0,
                            }
                        ],
                    },
                }
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart(user_id="User2")
        triggered_events = run(self.simulation, until=511)
        self.assertEqual(
            [
                {
                    "eventType": EventType.ARRIVED,
                    "time": 510.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 510.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

        triggered_events = run(self.simulation, until=531)
        self.assertEqual(
            [
                {
                    "eventType": EventType.ARRIVED,
                    "time": 530.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop3", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 530.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop3", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 530.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop3", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

        triggered_events = run(self.simulation, until=551)
        self.assertEqual(
            [
                {
                    "eventType": EventType.ARRIVED,
                    "time": 550.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 550.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )
        triggered_events = run(self.simulation, until=1440)
        self.assertEqual(
            [
                {
                    "eventType": EventType.DEPARTED,
                    "time": 560.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 560.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 580.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop3", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 580.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop3", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 1440.0 - 60,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop3", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 1440.0 - 60 + 15,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

    def test_reserve_on_boarding(self):
        run(self.simulation, until=480.0)

        self.simulation.reserve_user(
            user_id="User1",
            demand_id="DemandA",
            org="Stop2",
            dst="Stop3",
            dept=490.0,
        )
        triggered_events = run(self.simulation, until=480.1)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 480.0,
                    "details": {
                        "success": True,
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop3", "lat": ..., "lng": ...},
                                "dept": 510.0,
                                "arrv": 530.0,
                            }
                        ],
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 480.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart(user_id="User1")

        run(self.simulation, until=510)
        self.simulation.reserve_user(
            user_id="User2",
            demand_id="DemandB",
            org="Stop2",
            dst="Stop3",
            dept=510.0,
        )
        triggered_events = run_until_reserved(self.simulation)
        self.assertEqual(
            [
                {
                    "eventType": EventType.ARRIVED,
                    "time": 510.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.RESERVED,
                    "time": 510.0,
                    "details": {
                        "success": True,
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop3", "lat": ..., "lng": ...},
                                "dept": 510.0,
                                "arrv": 530.0,
                            }
                        ],
                    },
                },
            ],
            triggered_events,
        )
        self.simulation.ready_to_depart("User2")

        triggered_events = run(self.simulation, until=515)
        self.assertEqual(
            [
                {
                    "eventType": EventType.DEPARTED,
                    "time": 510.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 510.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 510.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

    def test_reserve_at_exact_time_when_finished_waiting(self):
        run(self.simulation, until=480.0)
        self.simulation.reserve_user(
            user_id="User1",
            demand_id="Demand",
            org="Stop1",
            dst="Stop2",
            dept=490.0,
        )
        self.simulation.reserve_user(
            user_id="User2",
            demand_id="Demand",
            org="Stop2",
            dst="Stop3",
            dept=880.0,
        )
        triggered_events = run(self.simulation, until=481)

        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 480.0,
                    "details": {
                        "success": True,
                        "userId": "User1",
                        "demandId": "Demand",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dept": 490.0,
                                "arrv": 520.0,
                            }
                        ],
                    },
                },
                {
                    "eventType": EventType.RESERVED,
                    "time": 480.0,
                    "details": {
                        "success": True,
                        "userId": "User2",
                        "demandId": "Demand",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop3", "lat": ..., "lng": ...},
                                "dept": 880.0,
                                "arrv": 900.0,
                            }
                        ],
                    },
                },
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart("User1")
        run(self.simulation, until=880.0)

        # A new reservation is received at exact time when finished waiting
        self.simulation.reserve_user(
            user_id="User3",
            demand_id="Demand",
            org="Stop3",
            dst="Stop1",
            dept=900.0,
        )
        self.simulation.ready_to_depart("User2")
        triggered_events = run(self.simulation, until=880.1)

        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 880.0,
                    "details": {
                        "success": True,
                        "userId": "User3",
                        "demandId": "Demand",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop3", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dept": 900.0,
                                "arrv": 915.0,
                            }
                        ],
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 880.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "Demand",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 880.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart("User3")

        run(self.simulation, until=915)
        triggered_events = run(self.simulation, until=916)
        self.assertEqual(
            [
                {
                    "eventType": EventType.ARRIVED,
                    "time": 915.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 915.0,
                    "details": {
                        "userId": "User3",
                        "demandId": "Demand",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                        "mobilityId": "trip",
                    },
                },
            ],
            triggered_events,
        )

    def test_two_users_lifetime(self):
        run(self.simulation, until=480.0)

        self.simulation.reserve_user(
            user_id="User1",
            demand_id="DemandA",
            org="Stop1",
            dst="Stop2",
            dept=490.0,
        )
        triggered_events = run(self.simulation, until=481.0)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 480.0,
                    "details": {
                        "success": True,
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dept": 490.0,
                                "arrv": 520.0,
                            }
                        ],
                    },
                }
            ],
            triggered_events,
        )

        self.simulation.reserve_user(
            user_id="User2",
            demand_id="DemandB",
            org="Stop3",
            dst="Stop2",
            dept=510.0,
        )
        triggered_events = run(self.simulation, until=482)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 481.0,
                    "details": {
                        "success": True,
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop3", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dept": 510.0,
                                "arrv": 530.0,
                            }
                        ],
                    },
                }
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart("User1")
        self.simulation.ready_to_depart("User2")

        triggered_events = run(self.simulation, until=1440)
        self.assertEqual(
            [
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 505.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop3", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 510.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop3", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 510.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop3", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 530.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 530.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 530.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 1440.0 - 60,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 1440.0 - 60 + 30,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

    def test_reserve_while_waiting_until_scheduled_user(self):
        run(self.simulation, until=480.0)
        self.simulation.reserve_user(
            user_id="User1",
            demand_id="Demand",
            org="Stop1",
            dst="Stop2",
            dept=490.0,
        )
        self.simulation.reserve_user(
            user_id="User2",
            demand_id="Demand",
            org="Stop2",
            dst="Stop3",
            dept=880.0,
        )
        triggered_events = run(self.simulation, until=481)

        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 480.0,
                    "details": {
                        "success": True,
                        "userId": "User1",
                        "demandId": "Demand",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dept": 490.0,
                                "arrv": 520.0,
                            }
                        ],
                    },
                },
                {
                    "eventType": EventType.RESERVED,
                    "time": 480.0,
                    "details": {
                        "success": True,
                        "userId": "User2",
                        "demandId": "Demand",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop3", "lat": ..., "lng": ...},
                                "dept": 880.0,
                                "arrv": 900.0,
                            }
                        ],
                    },
                },
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart("User1")
        run(self.simulation, until=600.0)

        # Since the reserved user has not yet arrived, the bus waits until the scheduled time.
        # At this time, a new reservation is received.
        self.simulation.reserve_user(
            user_id="User3",
            demand_id="Demand",
            org="Stop3",
            dst="Stop1",
            dept=655.0,
        )
        triggered_events = run(self.simulation, until=601)

        # There is enough time for the next schedule. The bus can drop off the newly reserved user first.
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 600.0,
                    "details": {
                        "success": True,
                        "userId": "User3",
                        "demandId": "Demand",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop3", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dept": 655.0,
                                "arrv": 670.0,
                            }
                        ],
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 600.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart("User3")
        run(self.simulation, until=655)
        triggered_events = run(self.simulation, until=656)
        self.assertEqual(
            [
                {
                    "eventType": EventType.DEPARTED,
                    "time": 655.0,
                    "details": {
                        "userId": "User3",
                        "demandId": "Demand",
                        "location": {"locationId": "Stop3", "lat": ..., "lng": ...},
                        "mobilityId": "trip",
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 655.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop3", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

        run(self.simulation, until=880)
        self.simulation.ready_to_depart("User2")

        triggered_events = run(self.simulation, until=881)
        self.assertEqual(
            [
                {
                    "eventType": EventType.DEPARTED,
                    "time": 880.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "Demand",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                        "mobilityId": "trip",
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 880.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

        run(self.simulation, until=900)
        triggered_events = run(self.simulation, until=901)
        self.assertEqual(
            [
                {
                    "eventType": EventType.ARRIVED,
                    "time": 900.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "location": {"locationId": "Stop3", "lat": ..., "lng": ...},
                        "mobilityId": "trip",
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 900.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "Demand",
                        "location": {"locationId": "Stop3", "lat": ..., "lng": ...},
                        "mobilityId": "trip",
                    },
                },
            ],
            triggered_events,
        )

    def test_two_reservations(self):
        run(self.simulation, until=480.0)

        self.simulation.reserve_user(
            user_id="User1",
            demand_id="DemandA",
            org="Stop1",
            dst="Stop2",
            dept=490.0,
        )
        triggered_events = run(self.simulation, until=481.0)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 480.0,
                    "details": {
                        "success": True,
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dept": 490.0,
                                "arrv": 520.0,
                            }
                        ],
                    },
                }
            ],
            triggered_events,
        )

        self.simulation.reserve_user(
            user_id="User2",
            demand_id="DemandB",
            org="Stop2",
            dst="Stop1",
            dept=510.0,
        )
        triggered_events = run(self.simulation, until=482.0)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 481.0,
                    "details": {
                        "success": True,
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "route": [
                            {
                                "org": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dept": 520.0,
                                "arrv": 550.0,
                            }
                        ],
                    },
                }
            ],
            triggered_events,
        )
        self.simulation.ready_to_depart(user_id="User1")
        self.simulation.ready_to_depart(user_id="User2")
        triggered_events = run(self.simulation, until=1440)
        self.assertEqual(
            [
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 520.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 520.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 520.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 520.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 550.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 550.0,
                    "details": {
                        "userId": "User2",
                        "demandId": "DemandB",
                        "mobilityId": "trip",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )

    def test_initial_stop(self):
        run(self.simulation, until=480.0)

        self.simulation.reserve_user(
            user_id="User1",
            demand_id="DemandA",
            org="Stop1",
            dst="Stop2",
            dept=490.0,
        )

        run(self.simulation, until=490.0)
        self.simulation.ready_to_depart(user_id="User1")

        run(self.simulation, until=1440.0 - 60)  # end_window

        # at stop2 before end window
        self.assertEqual(
            self.simulation.car_manager.mobilities["trip"].stop, self.stop2
        )

        run(self.simulation, until=1440.0 + 30.0)
        self.simulation.reserve_user(  # failed reservation (before start window)
            user_id="User2",
            demand_id="DemandB",
            org="Stop2",
            dst="Stop3",
            dept=1440.0 + 40.0,
        )
        self.assertEqual(  # at stop1
            self.simulation.car_manager.mobilities["trip"].stop, self.stop1
        )

    def test_depot_return_on_first_service_day_after_two_days_off(self):
        # The closing return should be scheduled even if service was unavailable at startup.
        self.trip.service.append_exception(BASE_DATE, added=False)
        self.trip.service.append_exception(BASE_DATE + timedelta(days=1), added=False)
        self.trip.service.append_exception(BASE_DATE + timedelta(days=2))
        sim = self.simulation
        reopening_day = 2 * 24 * 60

        self.assertEqual(run(sim, until=reopening_day + 480), [])
        sim.reserve_user("User1", "DemandA", "Stop1", "Stop2", reopening_day + 490)
        run(sim, until=reopening_day + 490)
        sim.ready_to_depart("User1")
        closing = reopening_day + 23 * 60
        run(sim, until=closing)

        car = sim.car_manager.mobilities["trip"]
        self.assertEqual(car.stop, self.stop2)
        departure, arrival = run(sim, until=closing + 31)
        self.assertEqual(
            [(event["eventType"], event["time"]) for event in (departure, arrival)],
            [(EventType.DEPARTED, closing), (EventType.ARRIVED, closing + 30)],
        )
        self.assertEqual(car.stop, self.stop1)

    def test_reservation_accepted_only_after_depot_return(self):
        # Reject requests during the depot return. Once the car is back,
        # accept the same request and wait until opening to dispatch it.
        sim = self.simulation
        car = sim.car_manager.mobilities["trip"]
        run(sim, until=480)
        sim.reserve_user("User1", "DemandA", "Stop1", "Stop2", 490)
        run(sim, until=490)
        sim.ready_to_depart("User1")

        run(sim, until=1380)
        self.assertEqual(car.stop, self.stop2)
        (departure,) = run(sim, until=1390)
        self.assertEqual(
            (departure["eventType"], departure["time"]),
            (EventType.DEPARTED, 1380),
        )
        self.assertIsNone(car.stop)

        self.assertFalse(sim.reservable("Stop2", "Stop3", dept=1510))
        sim.reserve_user("User2", "DemandB", "Stop2", "Stop3", 1510)
        rejected, depot_arrival = run(sim, until=1411)
        self.assertEqual(rejected["eventType"], EventType.RESERVED)
        self.assertFalse(rejected["details"]["success"])
        self.assertIsNone(car.find_reserved_user("User2"))
        self.assertEqual(
            (depot_arrival["eventType"], depot_arrival["time"]),
            (EventType.ARRIVED, 1410),
        )
        self.assertEqual(car.stop, self.stop1)

        self.assertTrue(sim.reservable("Stop2", "Stop3", dept=1510))
        sim.reserve_user("User2", "DemandB", "Stop2", "Stop3", 1510)
        (reservation,) = run(sim, until=1500)
        self.assertTrue(reservation["details"]["success"])
        (route,) = reservation["details"]["route"]
        self.assertEqual((route["dept"], route["arrv"]), (1530, 1550))
        sim.ready_to_depart("User2")

        (pickup_departure,) = run(sim, until=1501)
        self.assertEqual(
            (pickup_departure["eventType"], pickup_departure["time"]),
            (EventType.DEPARTED, 1500),
        )
        self.assertIsNone(car.stop)
        events = run(sim, until=1551)
        self.assertEqual(
            [
                (event["eventType"], event["time"])
                for event in events
                if event["details"]["userId"] == "User2"
            ],
            [
                (EventType.DEPARTED, route["dept"]),
                (EventType.ARRIVED, route["arrv"]),
            ],
        )


class OvernightServiceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        stops, network = make_three_stop_network()
        self.stop1 = stops["Stop1"]
        self.stop3 = stops["Stop3"]
        next_day = BASE_DATE + timedelta(days=1)
        service = Service(
            start_date=BASE_DATE,
            end_date=next_day,
            saturday=True,
            sunday=True,
        )
        service.append_exception(next_day, added=False)
        trip = Trip(
            service=service,
            stop_time=StopTime(
                group=Group(group_id=..., name=..., locations=list(stops.values())),
                start_window=timedelta(hours=25),
                end_window=timedelta(hours=28),
            ),
        )
        self.simulation = Simulation(
            start_time=datetime.combine(next_day, time()),
            enable_ortools=True,
            board_time=0,
            max_delay_time=30,
            network=network,
            trips={"trip": trip},
            settings=[
                CarSetting(
                    mobility_id="trip",
                    trip=trip,
                    capacity=2,
                    stop=self.stop1,
                )
            ],
        )
        self.simulation.start()

    def test_overnight_service_opens_and_closes_on_a_calendar_day_off(self):
        # The previous service day's 25:00-28:00 window still applies when
        # the current calendar date has no service of its own. Check pickup
        # at opening, the depot return at closing, and rejection afterward.
        sim = self.simulation
        car = sim.car_manager.mobilities["trip"]
        sim.reserve_user("User1", "DemandA", "Stop2", "Stop3", 90)
        (reservation,) = run(sim, until=60)
        self.assertTrue(reservation["details"]["success"])
        self.assertEqual(car.stop, self.stop1)
        sim.ready_to_depart("User1")

        events = run(sim, until=240)
        self.assertEqual(
            (events[0]["eventType"], events[0]["time"]),
            (EventType.DEPARTED, 60),
        )
        self.assertEqual(car.stop, self.stop3)
        depot_departure, depot_arrival = run(sim, until=256)
        self.assertEqual(
            (depot_departure["eventType"], depot_departure["time"]),
            (EventType.DEPARTED, 240),
        )
        self.assertEqual(
            (depot_arrival["eventType"], depot_arrival["time"]),
            (EventType.ARRIVED, 255),
        )
        self.assertEqual(car.stop, self.stop1)

        sim.reserve_user("User2", "DemandB", "Stop2", "Stop3", 300)
        (result,) = run(sim, until=301)
        self.assertFalse(result["details"]["success"])
        self.assertEqual(car.stop, self.stop1)


class TwoMobilityTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.base_datetime = datetime.combine(BASE_DATE, time())
        self.stop1 = Stop(stop_id="Stop1", name=..., lat=..., lng=...)
        self.stop2 = Stop(stop_id="Stop2", name=..., lat=..., lng=...)
        self.stop3 = Stop(stop_id="Stop3", name=..., lat=..., lng=...)
        self.stops = {"Stop1": self.stop1, "Stop2": self.stop2, "Stop3": self.stop3}
        self.network = Network()
        self.network.add_edge(self.stop1.stop_id, self.stop2.stop_id, 30, with_rev=True)
        self.network.add_edge(self.stop1.stop_id, self.stop3.stop_id, 40, with_rev=True)
        self.network.add_edge(self.stop2.stop_id, self.stop3.stop_id, 50, with_rev=True)
        self.trip1 = Trip(
            service=Service(
                start_date=self.base_datetime.date(),
                end_date=self.base_datetime.date() + timedelta(days=1),
                monday=True,
                tuesday=True,
                wednesday=True,
                thursday=True,
                friday=True,
                saturday=True,
                sunday=True,
            ),
            stop_time=StopTime(
                group=Group(
                    group_id=...,
                    name=...,
                    locations=[stop for stop in self.stops.values()],
                ),
                start_window=timedelta(hours=1),
                end_window=timedelta(hours=23),
            ),
        )
        self.trip2 = Trip(
            service=Service(
                start_date=self.base_datetime.date(),
                end_date=self.base_datetime.date() + timedelta(days=1),
                monday=True,
                tuesday=True,
                wednesday=True,
                thursday=True,
                friday=True,
                saturday=True,
                sunday=True,
            ),
            stop_time=StopTime(
                group=Group(
                    group_id=...,
                    name=...,
                    locations=[stop for stop in self.stops.values()],
                ),
                start_window=timedelta(hours=1),
                end_window=timedelta(hours=23),
            ),
        )

        self.simulation = Simulation(
            start_time=self.base_datetime,
            network=self.network,
            enable_ortools=True,
            board_time=0,
            max_delay_time=30,
            trips={"trip1": self.trip1, "trip2": self.trip2},
            settings=[
                CarSetting(
                    mobility_id="trip1",
                    trip=self.trip1,
                    capacity=1,
                    stop=self.stops["Stop1"],
                ),
                CarSetting(
                    mobility_id="trip2",
                    trip=self.trip2,
                    capacity=1,
                    stop=self.stops["Stop2"],
                ),
            ],
        )
        self.simulation.start()

    def test_no_operation_without_reservations(self):
        triggered_events = run(self.simulation, until=24 * 60)
        expected_events = []
        self.assertEqual(expected_events, triggered_events)

    def test_a_single_user_lifetime(self):
        run(self.simulation, until=480.0)

        self.simulation.reserve_user(
            user_id="User1",
            demand_id="DemandA",
            org="Stop1",
            dst="Stop2",
            dept=490.0,
        )
        triggered_events = run(self.simulation, until=480.1)
        self.assertEqual(
            [
                {
                    "eventType": EventType.RESERVED,
                    "time": 480.0,
                    "details": {
                        "success": True,
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip1",
                        "route": [
                            {
                                "org": {"locationId": "Stop1", "lat": ..., "lng": ...},
                                "dst": {"locationId": "Stop2", "lat": ..., "lng": ...},
                                "dept": 490.0,
                                "arrv": 520.0,
                            }
                        ],
                    },
                }
            ],
            triggered_events,
        )

        self.simulation.ready_to_depart(user_id="User1")
        triggered_events = run(self.simulation, until=1440)
        self.assertEqual(
            [
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip1",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 490.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip1",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 520.0,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip1",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 520.0,
                    "details": {
                        "userId": "User1",
                        "demandId": "DemandA",
                        "mobilityId": "trip1",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.DEPARTED,
                    "time": 1440.0 - 60,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip1",
                        "location": {"locationId": "Stop2", "lat": ..., "lng": ...},
                    },
                },
                {
                    "eventType": EventType.ARRIVED,
                    "time": 1440.0 - 60 + 30,
                    "details": {
                        "userId": None,
                        "demandId": None,
                        "mobilityId": "trip1",
                        "location": {"locationId": "Stop1", "lat": ..., "lng": ...},
                    },
                },
            ],
            triggered_events,
        )


if __name__ == "__main__":
    unittest.main()
