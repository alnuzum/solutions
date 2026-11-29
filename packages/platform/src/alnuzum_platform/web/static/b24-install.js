// The installation step of the Bitrix24 application: tell the portal the installation is finished.
// The portal then posts ONAPPINSTALL to the server, which checks everything itself.
BX24.init(function () {
  BX24.installFinish();
});
