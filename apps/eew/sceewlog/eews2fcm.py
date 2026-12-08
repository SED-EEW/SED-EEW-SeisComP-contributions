"""
Copyright (C) by ETHZ/SED

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published
by the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU Affero General Public License for more details.

Author: Billy Burgoa Rosso (billyburgoa@gmail.com)
"""

import os
import re
import time
import json
import uuid
import logging
from logging.handlers import TimedRotatingFileHandler
import configparser
import multiprocessing
import requests
import google.auth.transport.requests
from google.oauth2 import service_account
import firebase_admin
from firebase_admin import credentials as fb_credentials, firestore
import seiscomp
import seiscomp.system
from headlinealert import HeadlineAlert as hl


def _setup_worker_logger(log_dir, debug=True):
    """Configure a standard Python rotating file logger in SeisComP's logDir with 7-day retention."""
    logger = logging.getLogger("eews2fcm_worker")
    if not logger.handlers:
        logger.setLevel(logging.DEBUG if debug else logging.INFO)
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "eews2fcm_workers.log")
        handler = TimedRotatingFileHandler(
            log_path,
            when="midnight",
            interval=1,
            backupCount=7,
            encoding="utf-8",
            utc=True,
        )
        formatter = logging.Formatter(
            "%(asctime)s [%(processName)s:%(process)d] %(levelname)s: %(message)s"
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


def _fcm_worker_loop(queue, config_dict):
    """Background process dedicated exclusively to building and sending FCM notifications."""
    logger = _setup_worker_logger(config_dict["logDir"])
    logger.info(
        f"FCM worker process started (PID={os.getpid()}), topic='{config_dict['topic']}'. Waiting for events..."
    )

    try:
        hlalert = hl(config_dict["worldCitiesFile"])
        cities_dic = hlalert.csvFile2dic(hlalert.dataFile)

        scopes = ["https://www.googleapis.com/auth/firebase.messaging"]
        creds = service_account.Credentials.from_service_account_file(
            config_dict["serviceAccountFile"], scopes=scopes
        )
        auth_req = google.auth.transport.requests.Request()
        session = requests.Session()
        url = f"https://fcm.googleapis.com/v1/projects/{config_dict['projectId']}/messages:send"
        logger.debug("FCM worker credentials and cities dictionary loaded successfully.")
    except Exception as e:
        logger.error(f"Failed to initialize FCM worker resources: {e}")
        return

    while True:
        task = queue.get()
        if task is None:
            logger.info("FCM worker received shutdown signal. Exiting.")
            break

        try:
            logger.debug(
                f"Dequeued FCM task for event {task['evtid']} (update {task['updateNumber']})"
            )
            # Refresh OAuth2 token only when expired or not yet initialized
            if not creds.valid or not creds.token:
                logger.debug("Refreshing Google OAuth2 access token...")
                creds.refresh(auth_req)

            payload = eews2fcm.build_fcm_payload(
                raw_data=task,
                config_dict=config_dict,
                hlalert=hlalert,
                cities_dic=cities_dic,
                inject_topic_source=True,
            )

            headers = {"Authorization": f"Bearer {creds.token}"}
            response = session.post(url, headers=headers, json=payload, timeout=10.0)

            if response.status_code == 200:
                logger.info(
                    f"FCM notification sent for event {task['evtid']} (update {task['updateNumber']})"
                )
            else:
                logger.error(f"FCM HTTP {response.status_code}: {response.text}")
        except Exception as e:
            logger.error(f"Exception in FCM worker process: {e}")


def _firestore_worker_loop(queue, config_dict):
    """Isolated background process dedicated exclusively to Firestore logging."""
    logger = _setup_worker_logger(config_dict["logDir"])
    logger.info(f"Firestore worker process started (PID={os.getpid()}). Initializing client...")
    backoff_until = 0.0

    try:
        if not firebase_admin._apps:
            cred = fb_credentials.Certificate(config_dict["serviceAccountFile"])
            firebase_admin.initialize_app(cred)
        db = firestore.client()
        collection_name = config_dict["collectionName"]
        logger.info(
            f"Firestore worker ready for collection '{collection_name}'. Waiting for events..."
        )
    except Exception as e:
        logger.error(f"Failed to initialize Firestore in worker process: {e}")
        return

    while True:
        task = queue.get()
        if task is None:
            logger.info("Firestore worker received shutdown signal. Exiting.")
            break

        if time.time() < backoff_until:
            logger.debug(f"Skipping Firestore write for {task['evtid']} due to quota backoff.")
            continue

        try:
            evtid = task["evtid"]
            update_index = task["updateIndex"]
            payload = task["payload"]
            logger.debug(f"Dequeued Firestore write for {collection_name}/{evtid} (update {update_index})")

            doc_ref = db.collection(collection_name).document(evtid)
            doc_ref.set(payload, merge=True, timeout=3.0)
            logger.info(
                f"Saved info to Firestore: {collection_name}/{evtid} update {update_index}"
            )
        except Exception as e:
            err_msg = str(e)
            if "429" in err_msg or "Quota exceeded" in err_msg:
                backoff_until = time.time() + 900.0
                logger.warning(
                    "Firestore quota exceeded. Pausing Firestore writes for 15 minutes."
                )
            else:
                logger.error(f"Error saving event info to Firestore: {e}")

class eews2fcm:
    # Constructor needs FCM data file containing projectid, service file, and topic.
    # Language can be es-US or en-US. Default is es-US.
    def __init__(self, worldCitiesFile, language="es-US", fcmDataFile=None, logDir=None):
        self.oldFormat = (
            "%EVTID%;%MAG%;%DEPTH%;%LAT%;%LON%;%LIKELIHOOD%;%ORTIME%;%TIMENOW%;"
            "NULL;%AGENCY%;%STATUS%;%TYPE%;%LOCATION%;%ORID%;%MAGID%;%STAMAGNUM%;"
            "%TIME_NOWMS%;%DISTANCE%"
        )

        self.fcmDataFile = fcmDataFile
        self.authKey = ""
        self.topic = ""
        self.worldCitiesFile = worldCitiesFile
        self.hlalert = hl(self.worldCitiesFile)
        self.dic = self.hlalert.csvFile2dic(self.hlalert.dataFile)
        self.language = language
        self.agency = ""
        self.distance = 0
        self.projectId = ""
        self.serviceAccountFile = ""
        self.oldFormatSupport = False
        self.android = True
        self.ios = True

        # Default to SeisComP environment log directory if not explicitly passed
        self.logDir = logDir if logDir else seiscomp.system.Environment.Instance().logDir()

        # Variables for Firestore Event Info
        self.saveEvtInfo = False
        self.collectionName = ""

        # Separate processes and IPC queues to bypass Python GIL and gRPC contention
        self._fcm_queue = None
        self._fcm_process = None
        self._fs_queue = None
        self._fs_process = None

    def readFcmDataFile(self):
        if not self.fcmDataFile or not os.path.exists(self.fcmDataFile):
            seiscomp.logging.error("The file %s does not exist" % self.fcmDataFile)
            return -1

        config = configparser.RawConfigParser()
        try:
            config.read(self.fcmDataFile)
        except Exception:
            seiscomp.logging.error("Not possible to open %s " % self.fcmDataFile)
            return -1

        # Read Mandatory Configuration
        try:
            self.topic = config.get("TOPICS", "topic")
            self.serviceAccountFile = config.get("SERVICEFILE", "servicefile")
            self.projectId = config.get("PROJECTID", "projectid")
            self.oldFormatSupport = config.getboolean("SUPPORT_OLD_FORMAT", "oldformat")
            self.android = config.getboolean("ENABLED_OS", "android")
            self.ios = config.getboolean("ENABLED_OS", "ios")
        except Exception as er:
            seiscomp.logging.error(
                "Not possible to parse the configuration file (Mandatory sections)."
            )
            seiscomp.logging.error("Error message: %s" % repr(er))
            return -1

        # Read Optional EVENT_INFO Section
        try:
            self.saveEvtInfo = config.getboolean("EVENT_INFO", "save_evtinfo")
            self.collectionName = config.get("EVENT_INFO", "collection_name")
        except Exception:
            self.saveEvtInfo = False
            self.collectionName = ""
            seiscomp.logging.debug(
                "EVENT_INFO section not found or incomplete in FCM config. Firestore logging disabled."
            )

        self._start_workers()
        return 0

    def _get_worker_config(self):
        """Return a pickleable dictionary with configuration parameters for child processes."""
        return {
            "worldCitiesFile": self.worldCitiesFile,
            "language": self.language,
            "topic": self.topic,
            "serviceAccountFile": self.serviceAccountFile,
            "projectId": self.projectId,
            "oldFormatSupport": self.oldFormatSupport,
            "oldFormat": self.oldFormat,
            "android": self.android,
            "ios": self.ios,
            "collectionName": self.collectionName,
            "logDir": self.logDir,
        }

    def _start_workers(self):
        """Spawn isolated background processes for FCM and Firestore I/O."""
        cfg = self._get_worker_config()

        if self._fcm_process is None or not self._fcm_process.is_alive():
            self._fcm_queue = multiprocessing.Queue(maxsize=200)
            self._fcm_process = multiprocessing.Process(
                target=_fcm_worker_loop,
                args=(self._fcm_queue, cfg),
                name="FCMWorkerProcess",
                daemon=True,
            )
            self._fcm_process.start()
            seiscomp.logging.info(
                f"Started isolated FCM worker process. Logs: {os.path.join(self.logDir, 'eews2fcm_workers.log')}"
            )

        if self.saveEvtInfo and self.collectionName:
            if self._fs_process is None or not self._fs_process.is_alive():
                self._fs_queue = multiprocessing.Queue(maxsize=500)
                self._fs_process = multiprocessing.Process(
                    target=_firestore_worker_loop,
                    args=(self._fs_queue, cfg),
                    name="FirestoreWorkerProcess",
                    daemon=True,
                )
                self._fs_process.start()
                seiscomp.logging.info(
                    f"Started isolated Firestore worker process. Collection: {self.collectionName}"
                )

    def shutdown(self):
        """Gracefully stop background worker processes."""
        if self._fcm_queue is not None:
            try:
                self._fcm_queue.put_nowait(None)
            except Exception:
                pass
        if self._fs_queue is not None:
            try:
                self._fs_queue.put_nowait(None)
            except Exception:
                pass

    @staticmethod
    def _extract_event_primitives(ep, update_number=0):
        """Extract only primitive Python types from SeisComP C++ SWIG objects."""
        evt = ep.event(0)
        evtid = evt.publicID()
        agency = evt.creationInfo().agencyID()
        prefOrID = evt.preferredOriginID()
        prefMagID = evt.preferredMagnitudeID()
        origin = ep.findOrigin(prefOrID)
        magObj = origin.findMagnitude(prefMagID)

        mag = magObj.magnitude().value()
        lat = origin.latitude().value()
        lon = origin.longitude().value()
        depth = origin.depth().value()
        orTime = origin.time().value().seconds()
        now = time.time()
        nowms = int(time.time_ns() / 1000000)
        now_seconds = int(now)

        likelihood = "0.0"
        try:
            numStaMag = magObj.stationCount()
        except Exception:
            numStaMag = 0

        for x in range(magObj.commentCount()):
            c = magObj.comment(x)
            if c.id() == "likelihood":
                likelihood = c.text()
                break

        return {
            "evtid": str(evtid),
            "agency": str(agency),
            "prefOrID": str(prefOrID),
            "prefMagID": str(prefMagID),
            "mag": float(mag),
            "lat": float(lat),
            "lon": float(lon),
            "depth": float(depth),
            "orTime": int(orTime),
            "now": float(now),
            "nowms": int(nowms),
            "now_seconds": int(now_seconds),
            "likelihood": str(likelihood),
            "numStaMag": int(numStaMag),
            "updateNumber": int(update_number),
        }

    @staticmethod
    def compute_near_location(hlalert, cities_dic, language, epiLat, epiLon):
        """Compute nearest city string and epicentral distance."""
        epi = {"lat": epiLat, "lon": epiLon}
        np = hlalert.findNearestPlace(cities_dic, epi)
        dis = hlalert.distance(
            [float(np["lat"]), epi["lat"], float(np["lon"]), epi["lon"]]
        )
        azVal = hlalert.azimuth(
            [float(np["lat"]), epi["lat"], float(np["lon"]), epi["lon"]]
        )

        if language == "es-US":
            azTextSp = hlalert.direction(azVal, "es-US")
            location = hlalert.location(
                dis, azTextSp, np["city"], np["country"], language
            )
            return location, dis
        else:
            azTextEn = hlalert.direction(azVal, "en-US")
            location = hlalert.location(
                dis, azTextEn, np["city"], np["country"], language
            )
            return location, dis

    @classmethod
    def build_fcm_payload(
        cls,
        raw_data,
        config_dict,
        hlalert,
        cities_dic,
        inject_topic_source=False,
    ):
        """Build the FCM message dictionary from primitive data."""
        location, distance = cls.compute_near_location(
            hlalert,
            cities_dic,
            config_dict["language"],
            raw_data["lat"],
            raw_data["lon"],
        )

        mag_str = str(round(raw_data["mag"], 1))
        depth_str = str(round(raw_data["depth"], 1))
        lat_str = str(raw_data["lat"])
        lon_str = str(raw_data["lon"])
        dist_str = str(distance)

        evtPayload = {
            "notificationType": "eqNotification",
            "eventId": raw_data["evtid"],
            "magnitude": mag_str,  # forced to use strings for numbers
            "depth": depth_str,
            "latitude": lat_str,
            "longitude": lon_str,
            "likelihood": raw_data["likelihood"],
            "originTime": str(raw_data["orTime"]),
            "sentTime": str(raw_data["now"]),
            "agency": raw_data["agency"],
            "status": "automatic",
            "type": "alert",
            "location": location,
            "numArrivals": str(raw_data["numStaMag"]),
            "nearPlaceDist": dist_str,
            "message": "%OLDFORMAT%",
            "title": "someOldformatTitle",
            "body": "someOldformatBody",
            "magId": raw_data["prefMagID"],
            "updateNumber": str(raw_data["updateNumber"]),
        }

        if inject_topic_source:
            evtPayload["source"] = "topics"

        if config_dict["oldFormatSupport"]:
            oldMsg = config_dict["oldFormat"]
            oldMsg = oldMsg.replace("%EVTID%", raw_data["evtid"])
            oldMsg = oldMsg.replace("%AGENCY%", raw_data["agency"])
            oldMsg = oldMsg.replace("%MAG%", mag_str)
            oldMsg = oldMsg.replace("%DEPTH%", depth_str)
            oldMsg = oldMsg.replace("%LAT%", lat_str)
            oldMsg = oldMsg.replace("%LON%", lon_str)
            oldMsg = oldMsg.replace("%LIKELIHOOD%", raw_data["likelihood"])
            oldMsg = oldMsg.replace("%ORTIME%", str(raw_data["orTime"]))
            oldMsg = oldMsg.replace("%TIMENOW%", str(raw_data["now_seconds"]))
            oldMsg = oldMsg.replace("%STATUS%", "automatic")
            oldMsg = oldMsg.replace("%TYPE%", "alert")
            oldMsg = oldMsg.replace("%LOCATION%", location)
            oldMsg = oldMsg.replace("%ORID%", raw_data["prefOrID"])
            oldMsg = oldMsg.replace("%MAGID%", raw_data["prefMagID"])
            oldMsg = oldMsg.replace("%STAMAGNUM%", str(raw_data["numStaMag"]))
            oldMsg = oldMsg.replace("%TIME_NOWMS%", str(raw_data["nowms"]))
            oldMsg = oldMsg.replace("%DISTANCE%", dist_str)

            evtPayload["message"] = oldMsg
            evtPayload["body"] = "eqNotification"
            evtPayload["title"] = "oldNotif"

        apnsTimeToLiveInSeconds = int(time.time()) + 86400
        androidTimeToLiveInSeconds = "86400s"

        payload = {
            "message": {
                "topic": config_dict["topic"],
            }
        }

        if config_dict["android"]:
            payload["message"]["data"] = evtPayload.copy()
            payload["message"]["android"] = {
                "priority": "high",
                "ttl": androidTimeToLiveInSeconds,
            }

        if config_dict["ios"]:
            payload["message"]["apns"] = {
                "headers": {
                    "apns-priority": "10",
                    "apns-push-type": "alert",
                    "apns-expiration": str(apnsTimeToLiveInSeconds),
                },
                "payload": {
                    "aps": {
                        "alert": {
                            "title": "¡SISMO!",
                            "subtitle": f"Mag: {evtPayload['magnitude']}, {evtPayload['location']}",
                        },
                        "content-available": 1,
                        "mutable-content": 1,
                    },
                    "data": evtPayload.copy(),
                },
            }

        return payload

    def message_creator(self, ep, update_number=0):
        """Synchronous helper used only when storing eewmessage comments in SeisComP DB."""
        try:
            raw_data = self._extract_event_primitives(ep, update_number=update_number)
            self.agency = raw_data["agency"]
            return self.build_fcm_payload(
                raw_data=raw_data,
                config_dict=self._get_worker_config(),
                hlalert=self.hlalert,
                cities_dic=self.dic,
                inject_topic_source=False,
            )
        except Exception as e:
            seiscomp.logging.error("There was an error while using event parameter object")
            seiscomp.logging.error("Error message: %s" % e)
            return -1

    def send(self, ep, update_number=0):
        """Extract primitives and enqueue FCM notification to background process."""
        try:
            raw_data = self._extract_event_primitives(ep, update_number=update_number)
            if self._fcm_queue is not None:
                self._fcm_queue.put_nowait(raw_data)
        except Exception as e:
            seiscomp.logging.error(f"Failed to enqueue FCM notification: {e}")

    def save_info(self, ep, updateIndex):
        """Extract primitives and enqueue Firestore write to isolated background process."""
        if not self.saveEvtInfo or not self.collectionName or self._fs_queue is None:
            return

        try:
            evt = ep.event(0)
            evtid = self.firestore_safe_id(evt.publicID())
            prefOrID = evt.preferredOriginID()
            prefMagID = evt.preferredMagnitudeID()
            origin = ep.findOrigin(prefOrID)

            mag = origin.findMagnitude(prefMagID).magnitude().value()
            lat = origin.latitude().value()
            lon = origin.longitude().value()
            depth = origin.depth().value()
            orTime = origin.time().value().seconds()
            now = time.time() * 1000

            update_data = {
                "magnitude": float(round(mag, 1)),
                "depth": float(round(depth, 1)),
                "latitude": float(lat),
                "longitude": float(lon),
                "origintime": int(orTime),
                "senttime": int(now),
                "updatenumber": int(updateIndex),
            }

            payload = {
                "eqInfo": {
                    str(updateIndex): update_data
                }
            }

            self._fs_queue.put_nowait(
                {
                    "evtid": evtid,
                    "updateIndex": int(updateIndex),
                    "payload": payload,
                }
            )
        except Exception as e:
            seiscomp.logging.error(f"Error preparing Firestore event info: {e}")

    def firestore_safe_id(self, doc_id):
        doc_id = doc_id.strip()
        doc_id = doc_id.rsplit("/", 1)[-1]  # remove path
        doc_id = re.sub(r"[\x00-\x1F]", "", doc_id)  # remove control chars
        doc_id = re.sub(r"\s+", "_", doc_id)  # join with _ char in case of empty spaces

        if doc_id in {"", ".", ".."}:
            seiscomp.logging.error(
                f"Invalid Firestore document ID: {doc_id}. Setting this to UUID of 8 characters"
            )
            doc_id = f"{uuid.uuid4().hex[:8]}"

        return doc_id[:1500]  # enforce length limit


if __name__ == "__main__":
    pass
