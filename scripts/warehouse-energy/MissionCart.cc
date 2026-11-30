// Scripted warehouse traffic uses the world clock independently of robot actions.
#include <algorithm>
#include <chrono>
#include <fstream>
#include <iomanip>
#include <gz/plugin/Register.hh>
#include <gz/sim/Model.hh>
#include <gz/sim/System.hh>
#include <gz/sim/Util.hh>

class MissionCart : public gz::sim::System, public gz::sim::ISystemConfigure,
                    public gz::sim::ISystemPreUpdate, public gz::sim::ISystemPostUpdate
{
  gz::sim::Entity entity;
  gz::math::Pose3d parked;
  double dispatch, release, lastY, lastSample = -1;
  bool busy;
  std::ofstream trace;

 public:
  void Configure(const gz::sim::Entity &id, const std::shared_ptr<const sdf::Element> &sdf,
      gz::sim::EntityComponentManager &ecm, gz::sim::EventManager &) override
  {
    entity = id;
    parked = gz::sim::worldPose(entity, ecm);
    lastY = parked.Pos().Y();
    dispatch = sdf->Get<double>("dispatch");
    release = sdf->Get<double>("release");
    busy = sdf->Get<bool>("busy");
    trace.open(sdf->Get<std::string>("trace"));
    trace << "t,x,y\n" << std::setprecision(12);
  }

  void PreUpdate(const gz::sim::UpdateInfo &info, gz::sim::EntityComponentManager &ecm) override
  {
    if (info.paused || !busy) return;
    double t = std::chrono::duration<double>(info.simTime).count() - dispatch;
    double entered = std::clamp((t + 6.) / 6., 0., 1.);
    double departed = std::clamp((t - release) / 4., 0., 1.);
    double y = parked.Pos().Y() * (1. - entered + departed);
    if (y == lastY) return;
    auto target = parked;
    target.Pos().Y(y);
    gz::sim::Model(entity).SetWorldPoseCmd(ecm, target);
    lastY = y;
  }

  void PostUpdate(const gz::sim::UpdateInfo &info, const gz::sim::EntityComponentManager &ecm) override
  {
    double t = std::chrono::duration<double>(info.simTime).count();
    if (info.paused || t - lastSample < .1) return;
    lastSample = t;
    auto pos = gz::sim::worldPose(entity, ecm).Pos();
    // Keep the last physical samples available even if Gazebo needs a hard stop.
    trace << t << ',' << pos.X() << ',' << pos.Y() << std::endl;
  }
};

GZ_ADD_PLUGIN(MissionCart, gz::sim::System, gz::sim::ISystemConfigure,
              gz::sim::ISystemPreUpdate, gz::sim::ISystemPostUpdate)
